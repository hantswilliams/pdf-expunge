"""One call: a PDF and boxes in; a PDF with that content removed, and a report, out."""
from __future__ import annotations

import io
import math
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
import pikepdf

from .check import plain, still_readable, wanted_words
from .content import visible_box
from .errors import (
    BoxError,
    HiddenDataError,
    LabelError,
    PasswordNeededError,
    PdfExpungeError,
    StillReadableError,
    UnreadablePdfError,
)
from .flatten import LABEL_ENCODING, Label, PageResult, label_width, redact_pages, write_covers, write_labels
from .hidden import clean_bytes, describe, drop_annotations, finish_bytes, left_in, lift_marks
from .remove import Box
from .verify import quiet_pdfminer, text_away_from

LABEL_HEIGHT = 0.7      # a label's font size is at most this share of its box's height
LABEL_WIDTH = 0.9       # a label's text is at most this share of its box's width, so it stays clear of the edges
LABEL_MIN_SIZE = 4.0    # points: a label that only fits smaller than this is left out


@dataclass(frozen=True)
class PageReport:
    """What was done to one page that had a box."""
    characters: int = 0             # characters removed
    pictures_changed: int = 0       # images with a part blanked
    pictures_removed: int = 0       # images removed whole
    drawings_removed: int = 0       # lines and shapes a box covered whole
    became_picture: bool = False    # the page is now a picture: its text cannot be searched or selected
    reasons: tuple[str, ...] = ()   # why it became one
    labels: int = 0                 # labels written on boxes
    labels_left_out: int = 0        # labels too long for their box at any readable size


@dataclass(frozen=True)
class Report:
    """What was removed. Counts, page numbers and reasons; never text from the PDF."""
    pages: dict[int, PageReport] = field(default_factory=dict)      # by page number from 1
    hidden: dict = field(default_factory=dict)      # what was kept off the pages, by kind

    @property
    def picture_pages(self) -> list[int]:
        """The pages that became pictures."""
        return [number for number, page in self.pages.items() if page.became_picture]

    @property
    def hidden_summary(self) -> str:
        """`hidden` in words: "2 bookmarks removed, JavaScript"."""
        return describe(self.hidden)


@dataclass(frozen=True)
class Redaction:
    """What `redact` returns."""
    pdf: bytes = field(repr=False)
    report: Report


def redact(pdf: str | os.PathLike[str] | bytes, boxes: Mapping[int, Iterable[Sequence[float]]],
           must_not_remain: Iterable[str] = (), *,
           labels: Mapping[int, Iterable[tuple[Sequence[float], str]]] | None = None) -> Redaction:
    """Take what is under `boxes` out of a PDF, and everything it keeps off its pages.

    `boxes`: by page number from 1, each `(x0, y0, x1, y1)` in points in the
    page's own coordinates: from the bottom left, before the page is turned
    (/Rotate). A page whose MediaBox starts at 0, 0, as nearly all do, starts there.

    `must_not_remain`: words that must not be readable on any page at the
    end, boxed or not. Case and spaces are ignored. If one is,
    `StillReadableError` is raised and there is no PDF.

    `labels`: by page number from 1, each `(box, text)`: text to write in
    white on a box's black cover, such as "[NAME]". The box must be one of
    that page's `boxes`. The text is as large as fits the box, and reads
    upright on the page as displayed. A label that would be smaller than 4
    points is left out, and the page's report counts it. A label that is
    blank, has a character outside Western European letters, or holds a word
    of `must_not_remain` raises `LabelError` before anything is done.

    A page that cannot be changed safely becomes a picture with black boxes,
    and the report says so. Redaction marks another program left unapplied
    are applied too. Any failure is a `PdfExpungeError`; a path that cannot
    be read is the usual `OSError`.

    Not safe to call from several threads at once; use separate processes.
    """
    words = wanted_words(must_not_remain)
    if not isinstance(boxes, Mapping):
        raise TypeError("boxes must be a dict: page number -> list of (x0, y0, x1, y1)")
    boxes = {page_number: list(given) for page_number, given in boxes.items()}
    if labels is not None and not isinstance(labels, Mapping):
        raise TypeError("labels must be a dict: page number -> list of (box, text)")
    labels = {page_number: list(given) for page_number, given in (labels or {}).items()}
    data = bytes(pdf) if isinstance(pdf, (bytes, bytearray, memoryview)) else Path(pdf).read_bytes()
    try:
        return _redact(data, boxes, list(words), labels)
    except (PdfExpungeError, MemoryError):
        raise
    except Exception as error:
        # the libraries' own messages can quote the document
        raise UnreadablePdfError(f"the PDF could not be redacted ({type(error).__name__})") from None


@quiet_pdfminer
def _redact(data: bytes, boxes_by_number: dict[int, list], words: list[str],
            labels_by_number: dict[int, list]) -> Redaction:
    """`redact`, on bytes. `boxes_by_number` and `labels_by_number` are keyed
    by page number, from 1, as the caller gave them. Everything inside works
    with `page_index`, from 0, and the report goes back to page numbers at
    the very end."""
    data = _opened(data)
    boxes = _checked_boxes(data, boxes_by_number)       # by page index from here on
    texts = _checked_labels(labels_by_number, boxes, words)
    data, mark_boxes, marks = lift_marks(data)
    for page_index, found in mark_boxes.items():
        boxes.setdefault(page_index, []).extend(found)

    data, hidden = clean_bytes(data)
    if marks:
        hidden["redaction_marks"] = marks
    source = drop_annotations(data, boxes)       # a link left under a box would fail its page's check
    # the words are not given to the page checks: a page they fail becomes a
    # picture, on which a word that has no box is still there to be seen
    labels = _fitted_labels(source, texts)
    data, results = redact_pages(source, boxes, labels=labels.on_pictures)
    data = _with_covers(data, boxes, results, labels)

    data, finished, image_counts = finish_bytes(data)
    hidden.update(finished)
    if image_counts["stripped"]:
        hidden["picture_metadata"] = image_counts["stripped"]
    if image_counts["unreadable"]:
        raise HiddenDataError(f"{image_counts['unreadable']} picture(s) too damaged to take their hidden data out")
    left_over = left_in(data)
    if left_over:
        raise HiddenDataError("hidden data is still in the PDF: " + ", ".join(sorted(left_over)))

    if words:
        boxes_on_pictures = {page_index: boxes[page_index]
                             for page_index, result in results.items() if result.flattened}
        pages_with_words = _pages_with(words, data) | _drawn_with(words, source, boxes_on_pictures)
        if pages_with_words:
            raise StillReadableError(page_index + 1 for page_index in pages_with_words)

    # back to page numbers, from 1, for the caller
    reports_by_number = {page_index + 1: _page_report(result, labels, page_index)
                         for page_index, result in sorted(results.items())}
    return Redaction(data, Report(reports_by_number, hidden))


def _opened(data: bytes) -> bytes:
    """The PDF as qpdf reads it, written out plain, so that every later
    reader sees the same file: repaired if it was damaged, not encrypted, and
    without anything older that an edited PDF still carries."""
    try:
        with pikepdf.open(io.BytesIO(data)) as pdf:
            if not len(pdf.pages):
                raise UnreadablePdfError("the PDF has no pages")
            for page in pdf.pages:
                _mend_page_boxes(page)
            buffer = io.BytesIO()
            pdf.save(buffer)
    except pikepdf.PasswordError:
        raise PasswordNeededError("the PDF needs a password") from None
    except pikepdf.PdfError:
        raise UnreadablePdfError("not a PDF, or too damaged to read") from None
    return buffer.getvalue()


def _mend_page_boxes(page: pikepdf.Page) -> None:
    """Readers disagree about a page box that is not four numbers. Without a
    page size nothing can be placed; the other boxes are optional."""
    def is_four_numbers(value) -> bool:
        try:
            return len(value) == 4 and all(math.isfinite(float(number)) for number in value)
        except (TypeError, ValueError, OverflowError):
            return False
    try:
        size = page.mediabox
    except Exception:
        size = None
    if not is_four_numbers(size):
        raise UnreadablePdfError("a page has no readable size")
    if not is_four_numbers(page.cropbox):
        page.obj["/CropBox"] = size       # its own, in place of one that may be inherited
    for key in ("/BleedBox", "/TrimBox", "/ArtBox"):
        if key in page.obj and not is_four_numbers(page.obj[key]):
            del page.obj[key]


def _checked_boxes(data: bytes, boxes_by_number: dict[int, list]) -> dict[int, list[Box]]:
    """The caller's boxes, checked: every one four numbers and on its page.
    Takes them by page number (from 1) and returns them by page index (from 0)."""
    out: dict[int, list[Box]] = {}
    with pikepdf.open(io.BytesIO(data)) as pdf:
        count = len(pdf.pages)
        for page_number, given in boxes_by_number.items():
            if isinstance(page_number, bool) or not isinstance(page_number, int) or not 1 <= page_number <= count:
                raise BoxError(f"there is no page {page_number!r}: the PDF has pages 1 to {count}")
            page_index = page_number - 1
            page = pdf.pages[page_index]
            media_box, visible = [float(number) for number in page.mediabox], visible_box(page)
            # what is cropped away is still in the file, and can be boxed too
            edges = (min(media_box[0], media_box[2], visible[0]), min(media_box[1], media_box[3], visible[1]),
                     max(media_box[0], media_box[2], visible[2]), max(media_box[1], media_box[3], visible[3]))
            for box in given:
                try:
                    x0, y0, x1, y1 = (float(number) for number in box)
                except (TypeError, ValueError):
                    raise BoxError(f"page {page_number}: a box must be four numbers, (x0, y0, x1, y1)") from None
                if not all(map(math.isfinite, (x0, y0, x1, y1))) or x0 >= x1 or y0 >= y1:
                    raise BoxError(f"page {page_number}: a box is empty: x0 must be less than x1, and y0 than y1")
                if x0 >= edges[2] or x1 <= edges[0] or y0 >= edges[3] or y1 <= edges[1]:
                    raise BoxError(f"page {page_number}: a box is off the page")
                out.setdefault(page_index, []).append((x0, y0, x1, y1))
    return out


def _checked_labels(labels_by_number: dict[int, list], boxes: dict[int, list[Box]],
                    words: list[str]) -> dict[int, list[tuple[Box, str]]]:
    """The caller's labels, checked: each on one of its page's boxes, one to
    a box, with text Helvetica can show and no word that must not remain.
    Takes them by page number (from 1) and returns them by page index (from 0)."""
    plain_words = [plain(word) for word in words]
    out: dict[int, list[tuple[Box, str]]] = {}
    for page_number, given in labels_by_number.items():
        page_boxes = boxes.get(page_number - 1, []) if isinstance(page_number, int) else []
        labelled: set[Box] = set()
        for label in given:
            try:
                corners, text = label
                box = tuple(float(number) for number in corners)
            except (TypeError, ValueError):
                raise LabelError(f"page {page_number}: a label must be (box, text)") from None
            if box not in page_boxes:
                raise LabelError(f"page {page_number}: a label's box is not one of the page's boxes")
            if box in labelled:
                raise LabelError(f"page {page_number}: a box has two labels")
            if not isinstance(text, str) or not text.strip():
                raise LabelError(f"page {page_number}: a label is blank")
            try:
                text.encode(LABEL_ENCODING)
            except UnicodeEncodeError:
                raise LabelError(f"page {page_number}: a label has a character outside "
                                 "Western European letters") from None
            if not text.isprintable():
                raise LabelError(f"page {page_number}: a label has a character that cannot be shown")
            if any(plain_word in plain(text) for plain_word in plain_words):
                raise LabelError(f"page {page_number}: a label holds a word that must not remain")
            labelled.add(box)
            out.setdefault(page_number - 1, []).append((box, text))
    return out


@dataclass
class _Labels:
    """The labels as they will be written, by page index."""
    on_text_pages: dict[int, list[Label]] = field(default_factory=dict)    # if the page keeps its text
    on_pictures: dict[int, list[Label]] = field(default_factory=dict)      # if the page becomes a picture
    units: dict[int, float] = field(default_factory=dict)                  # each page's /UserUnit
    left_out: dict[int, int] = field(default_factory=dict)                 # how many did not fit


def _fitted_labels(data: bytes, texts: dict[int, list[tuple[Box, str]]]) -> _Labels:
    """Each label with its font size: the largest, up to LABEL_HEIGHT of its
    box's height, at which the text fits LABEL_WIDTH of the box's width, both
    as the page is displayed. A label is centred in its box: it is given a strip of the
    box, as high as its text needs, to be written in."""
    labels = _Labels()
    if not texts:
        return labels
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for page_index, given in texts.items():
            page = pdf.pages[page_index]
            turn = _rotation(page)      # text turned this far reads upright on the page as displayed
            unit = _user_unit(page)
            labels.units[page_index] = unit
            for (x0, y0, x1, y1), text in given:
                along, across = (x1 - x0, y1 - y0) if turn % 180 == 0 else (y1 - y0, x1 - x0)
                size = min(LABEL_HEIGHT * across, LABEL_WIDTH * along / label_width(text, 1.0))     # in the page's units
                points = math.floor(size * unit * 100) / 100
                if points < LABEL_MIN_SIZE:
                    labels.left_out[page_index] = labels.left_out.get(page_index, 0) + 1
                    continue
                half = points / unit / LABEL_HEIGHT / 2
                if turn % 180 == 0:
                    middle = (y0 + y1) / 2
                    strip = (x0, middle - half, x1, middle + half)
                else:
                    middle = (x0 + x1) / 2
                    strip = (middle - half, y0, middle + half, y1)
                labels.on_text_pages.setdefault(page_index, []).append((strip, text, points, turn))
                # a picture of the page is not turned, and has no /UserUnit: the label
                # runs left to right on it, its size in the page's own units
                labels.on_pictures.setdefault(page_index, []).append((strip, text, points / unit, 0))
    return labels


def _rotation(page: pikepdf.Page) -> int:
    """The page's /Rotate, its own or inherited, as a quarter turn: 0, 90, 180 or 270."""
    node = page.obj
    for _ in range(64):
        if "/Rotate" in node:
            try:
                return round(float(node["/Rotate"]) / 90) * 90 % 360
            except (TypeError, ValueError):
                return 0
        node = node.get("/Parent")
        if node is None:
            break
    return 0


def _user_unit(page: pikepdf.Page) -> float:
    """The page's /UserUnit: how many points one unit of its user space is."""
    try:
        unit = float(page.obj.get("/UserUnit", 1))
    except (TypeError, ValueError):
        return 1.0
    return unit if math.isfinite(unit) and unit > 0 else 1.0


def _with_covers(data: bytes, boxes: dict[int, list[Box]], results: dict[int, PageResult],
                 labels: _Labels) -> bytes:
    """The black boxes and their labels, on the pages that kept their text; a picture has its own."""
    text_pages = [page_index for page_index, result in results.items() if not result.flattened]
    if not text_pages:
        return data
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for page_index in text_pages:
            write_covers(pdf, pdf.pages[page_index], boxes[page_index])
            write_labels(pdf, pdf.pages[page_index], labels.on_text_pages.get(page_index, []),
                         labels.units.get(page_index, 1.0))
        buffer = io.BytesIO()
        pdf.save(buffer)
    return buffer.getvalue()


def _pages_with(words: list[str], data: bytes) -> set[int]:
    """The page indexes (from 0) on which PDFium or pdfplumber reads one of `words`."""
    found = {page_number - 1 for page_number in still_readable(data, words)}
    plain_words = [plain(word) for word in words]
    with pdfplumber.open(io.BytesIO(data)) as doc:
        for page_index, page in enumerate(doc.pages):
            # in reading order, and in the order it is drawn
            texts = page.extract_text() or "", "".join(char["text"] for char in page.chars)
            if any(plain_word in plain(text) for plain_word in plain_words for text in texts):
                found.add(page_index)
            page.close()
    return found


def _drawn_with(words: list[str], source: bytes, boxes_on_pictures: dict[int, list[Box]]) -> set[int]:
    """Of the pages that became pictures, the indexes of those that show one
    of `words`: its text is removed from the page, but whoever looks at the
    picture can read it. Read from the page as it was drawn, what is under a
    box left out."""
    plain_words = [plain(word) for word in words]
    return {page_index for page_index, texts in text_away_from(source, boxes_on_pictures).items()
            if any(plain_word in plain(text) for plain_word in plain_words for text in texts)}


def _page_report(result: PageResult, labels: _Labels, page_index: int) -> PageReport:
    """The public report of one page, from what `redact_pages` recorded."""
    left_out = labels.left_out.get(page_index, 0)
    if result.flattened:
        return PageReport(became_picture=True, reasons=tuple(result.reasons), labels=len(result.labels),
                          labels_left_out=left_out)
    removal = result.removal
    return PageReport(removal.glyphs, removal.images, removal.images_out, removal.drawings,
                      labels=len(labels.on_text_pages.get(page_index, [])), labels_left_out=left_out)
