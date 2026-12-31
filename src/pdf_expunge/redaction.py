"""One call: a PDF and boxes in; a PDF with that content gone, and a report, out."""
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
    PasswordNeededError,
    PdfExpungeError,
    StillReadableError,
    UnreadablePdfError,
)
from .flatten import PageResult, redact_pages, write_covers
from .hidden import clean_bytes, describe, drop_annotations, finish_bytes, left_in, lift_marks
from .remove import Box
from .verify import quiet_pdfminer, text_away_from


@dataclass(frozen=True)
class PageReport:
    """What was done to one page that had a box."""
    characters: int = 0             # characters taken out
    pictures_changed: int = 0       # pictures with a part blanked
    pictures_removed: int = 0       # pictures taken out whole
    drawings_removed: int = 0       # lines and shapes a box covered whole
    became_picture: bool = False    # the page is now a picture: its text cannot be searched or selected
    reasons: tuple[str, ...] = ()   # why it became one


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
           must_not_remain: Iterable[str] = ()) -> Redaction:
    """Take what is under `boxes` out of a PDF, and everything it keeps off its pages.

    `boxes`: by page number from 1, each `(x0, y0, x1, y1)` in points in the
    page's own coordinates: from the bottom left, before the page is turned
    (/Rotate). A page whose MediaBox starts at 0, 0, as nearly all do, starts there.

    `must_not_remain`: words that must not be readable on any page at the
    end, boxed or not. Case and spaces are ignored. If one is,
    `StillReadableError` is raised and there is no PDF.

    A page that cannot be changed safely becomes a picture with black boxes,
    and the report says so. Redaction marks another program left unapplied
    are applied too. Any failure is a `PdfExpungeError`; a path that cannot
    be read is the usual `OSError`.

    Not safe to call from several threads at once; use separate processes.
    """
    words = wanted_words(must_not_remain)
    if not isinstance(boxes, Mapping):
        raise TypeError("boxes must be a dict: page number -> list of (x0, y0, x1, y1)")
    boxes = {page: list(given) for page, given in boxes.items()}
    data = bytes(pdf) if isinstance(pdf, (bytes, bytearray, memoryview)) else Path(pdf).read_bytes()
    try:
        return _redact(data, boxes, list(words))
    except (PdfExpungeError, MemoryError):
        raise
    except Exception as error:
        # the libraries' own messages can quote the document
        raise UnreadablePdfError(f"the PDF could not be redacted ({type(error).__name__})") from None


@quiet_pdfminer
def _redact(data: bytes, boxes: dict[int, list], words: list[str]) -> Redaction:
    data = _opened(data)
    areas = _checked(data, boxes)
    data, marked, marks = lift_marks(data)
    for page, found in marked.items():
        areas.setdefault(page, []).extend(found)

    data, hidden = clean_bytes(data)
    if marks:
        hidden["redaction_marks"] = marks
    source = drop_annotations(data, areas)       # a link left under a box would fail its page's check
    # the words are not given to the page checks: a page they fail becomes a
    # picture, on which a word that has no box is still there to be seen
    data, results = redact_pages(source, areas)
    data = _covered(data, areas, results)

    data, finished, image_counts = finish_bytes(data)
    hidden.update(finished)
    if image_counts["stripped"]:
        hidden["picture_metadata"] = image_counts["stripped"]
    if image_counts["unreadable"]:
        raise HiddenDataError(f"{image_counts['unreadable']} picture(s) too damaged to take their hidden data out")
    left = left_in(data)
    if left:
        raise HiddenDataError("hidden data is still in the PDF: " + ", ".join(sorted(left)))

    if words:
        as_pictures = {page: areas[page] for page, result in results.items() if result.flattened}
        remaining = _pages_with(words, data) | _drawn_with(words, source, as_pictures)
        if remaining:
            raise StillReadableError(page + 1 for page in remaining)
    return Redaction(data, Report({page + 1: _page_report(result) for page, result in sorted(results.items())}, hidden))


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
            out = io.BytesIO()
            pdf.save(out)
    except pikepdf.PasswordError:
        raise PasswordNeededError("the PDF needs a password") from None
    except pikepdf.PdfError:
        raise UnreadablePdfError("not a PDF, or too damaged to read") from None
    return out.getvalue()


def _mend_page_boxes(page: pikepdf.Page) -> None:
    """Readers disagree about a page box that is not four numbers. Without a
    page size nothing can be placed; the other boxes are optional."""
    def numbers(value) -> bool:
        try:
            return len(value) == 4 and all(math.isfinite(float(v)) for v in value)
        except (TypeError, ValueError, OverflowError):
            return False
    try:
        size = page.mediabox
    except Exception:
        size = None
    if not numbers(size):
        raise UnreadablePdfError("a page has no readable size")
    if not numbers(page.cropbox):
        page.obj["/CropBox"] = size       # its own, in place of one that may be inherited
    for key in ("/BleedBox", "/TrimBox", "/ArtBox"):
        if key in page.obj and not numbers(page.obj[key]):
            del page.obj[key]


def _checked(data: bytes, boxes: dict[int, list]) -> dict[int, list[Box]]:
    """`boxes` by page from 0, every one of them on its page."""
    out: dict[int, list[Box]] = {}
    with pikepdf.open(io.BytesIO(data)) as pdf:
        count = len(pdf.pages)
        for number, given in boxes.items():
            if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= count:
                raise BoxError(f"there is no page {number!r}: the PDF has pages 1 to {count}")
            page = pdf.pages[number - 1]
            sheet, shown = [float(v) for v in page.mediabox], visible_box(page)
            # what is cropped away is still in the file, and can be boxed too
            edges = (min(sheet[0], sheet[2], shown[0]), min(sheet[1], sheet[3], shown[1]),
                     max(sheet[0], sheet[2], shown[2]), max(sheet[1], sheet[3], shown[3]))
            for box in given:
                try:
                    x0, y0, x1, y1 = (float(v) for v in box)
                except (TypeError, ValueError):
                    raise BoxError(f"page {number}: a box must be four numbers, (x0, y0, x1, y1)") from None
                if not all(map(math.isfinite, (x0, y0, x1, y1))) or x0 >= x1 or y0 >= y1:
                    raise BoxError(f"page {number}: a box is empty: x0 must be less than x1, and y0 than y1")
                if x0 >= edges[2] or x1 <= edges[0] or y0 >= edges[3] or y1 <= edges[1]:
                    raise BoxError(f"page {number}: a box is off the page")
                out.setdefault(number - 1, []).append((x0, y0, x1, y1))
    return out


def _covered(data: bytes, areas: dict[int, list[Box]], results: dict[int, PageResult]) -> bytes:
    """The black boxes, on the pages that kept their text; a picture has its own."""
    kept = [page for page, result in results.items() if not result.flattened]
    if not kept:
        return data
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for page in kept:
            write_covers(pdf, pdf.pages[page], areas[page])
        out = io.BytesIO()
        pdf.save(out)
    return out.getvalue()


def _pages_with(words: list[str], data: bytes) -> set[int]:
    """The pages (from 0) on which PDFium or pdfplumber reads one of `words`."""
    found = {number - 1 for number in still_readable(data, words)}
    forms = [plain(word) for word in words]
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for number, page in enumerate(pdf.pages):
            # in reading order, and in the order it is drawn
            texts = page.extract_text() or "", "".join(char["text"] for char in page.chars)
            if any(form in plain(text) for form in forms for text in texts):
                found.add(number)
            page.close()
    return found


def _drawn_with(words: list[str], source: bytes, pictures: dict[int, list[Box]]) -> set[int]:
    """Of the pages that became pictures, those that show one of `words`: its
    text is gone from the page, but whoever looks at the picture can read it.
    Read from the page as it was drawn, what is under a box left out."""
    forms = [plain(word) for word in words]
    return {page for page, texts in text_away_from(source, pictures).items()
            if any(form in plain(text) for form in forms for text in texts)}


def _page_report(result: PageResult) -> PageReport:
    if result.flattened:
        return PageReport(became_picture=True, reasons=tuple(result.reasons))
    r = result.removal
    return PageReport(r.glyphs, r.images, r.images_out, r.drawings)
