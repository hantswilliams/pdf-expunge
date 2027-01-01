"""Pages the redactor cannot vouch for become a picture of the original.

If a page can't be edited or fails verification, PDFium renders the page
from the original input to this step. We paint the boxes black and replace
the page with that image. The page loses its searchable text.

In detail: the page is one that `pdf_expunge.remove.remove` refuses, or one
that fails a check of `pdf_expunge.verify`. It is drawn from the file as it
came in, never from the half-changed page, as displayed (CropBox, /Rotate
applied), at RASTERIZE_DPI, and written without loss. Afterwards the page
holds that picture and nothing else.

`redact_pages` is the whole round: remove, save, check, flatten what must
be, save again. Nothing is drawn over the boxes of the pages that kept
their text: that cover is the caller's, and `write_covers` writes it.

A label is text written on a box, such as "[NAME]": white Helvetica on the
black cover. `write_labels` writes labels on a page that kept its text, after
its covers. `flatten` writes them over the picture of a page that became one.
"""
from __future__ import annotations

import ctypes
import io
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from pikepdf import Array, Dictionary, Name
from pypdfium2 import raw

from .content import Fonts, layout, page_resources, visible_box
from .remove import PIXELS, UNDER, WHOLE, Box, Removal, remove
from .verify import check_pages

RASTERIZE_DPI = 150
MAX_PIXELS = 50_000_000    # of one page's picture (A0 at 150 dpi is 35 million): a larger page is drawn coarser
COVER_PAD = 0.5            # points: a cover reaches this far outside its box, so no edge shows
# What a flattened page keeps of its dictionary. The rest is removed with its
# content: annotations, actions, thumbnail, private data, structure, beads.
PICTURE_PAGE_KEEP = ("/Type", "/Parent")
PLACE_TOL = 0.5            # points: how far the caller's whole page may be from the page's visible box
MISPLACED = "the boxes are not where the page is"
NOT_PARSED = "drawing instructions that cannot be read"

# box, text, font size in points, turned this many degrees anticlockwise (a quarter turn)
Label = tuple[Box, str, float, int]
LABEL_FONT = "/ExpungeHelv"     # the name a page's resources give the labels' font
LABEL_BASELINE = 1.075          # a label's baseline is this many font sizes in from the edge its text hangs from
LABEL_ENCODING = "cp1252"       # the characters Helvetica has: Western European letters


@dataclass
class PageResult:
    """What became of one page with a box."""
    removal: Removal                                   # what the boxes removed
    image_removal: Removal | None = None               # what the boxes for images alone removed
    reasons: list[str] = field(default_factory=list)   # why it was flattened: what remove refused, or the checks
    flattened: bool = False                            # the page is now a picture
    labels: list[str] = field(default_factory=list)    # a flattened page: the labels written over its picture


def redact_pages(original: bytes, boxes: dict[int, list[Box]], *, words: dict[int, Iterable[str]] | None = None,
                 text: bool = True, images: str = PIXELS, drawings: bool = True, share: float = UNDER,
                 dpi: int = RASTERIZE_DPI, labels: dict[int, list[Label]] | None = None,
                 image_boxes: dict[int, list[Box]] | None = None,
                 whole_pages: dict[int, Box] | None = None) -> tuple[bytes, dict[int, PageResult]]:
    """Remove what is under `boxes` (0-based page -> PDF user space) from the
    file `original`, check every page with a box, and flatten from `original`
    each page that was refused or failed a check. `words`: per page, the
    words check (a) must not find. `image_boxes`: per page, boxes under which
    only the images are removed, each whole, before `boxes` are seen to.
    Returns the file as saved and what became of each page with a box. A
    flattened page has every box of both kinds black, and the `labels` given
    for it written over its picture. The labels of a page that keeps its
    text are the caller's to write, after its covers (`write_labels`).

    `whole_pages`: per page, the whole page as the caller's conversion to
    user space places it. Where that is not the page's visible box
    (`visible_box`) to PLACE_TOL, the caller's boxes are not where it means
    them either: the page is burned whole, a black picture with nothing on
    it, since no box placed on it can be trusted, in the picture either."""
    image_boxes = {page_index: list(given) for page_index, given in (image_boxes or {}).items() if given}
    boxes = {page_index: list(given) for page_index, given in boxes.items() if given}
    pdf = pikepdf.open(io.BytesIO(original))
    try:
        fonts = Fonts(original)
        results: dict[int, PageResult] = {}
        misplaced = {page_index for page_index, whole_page in (whole_pages or {}).items()
                     if max(abs(a - b) for a, b in zip(whole_page, visible_box(pdf.pages[page_index]))) > PLACE_TOL}

        # 1. Remove, page by page. `contents` keeps each page's content as
        # `remove` read it from `original`, for the checks, which read the
        # same page of the same bytes.
        contents: dict = {}
        for page_index in sorted(set(boxes) | set(image_boxes)):
            if page_index in misplaced:
                results[page_index] = PageResult(Removal(cannot=[MISPLACED]))
                continue
            try:
                page = pdf.pages[page_index]
                content = layout(page, fonts)
            except Exception:       # damaged: PDFium may still draw it
                results[page_index] = PageResult(Removal(cannot=[NOT_PARSED]))
                continue
            image_removal = None
            if page_index in image_boxes:
                image_removal = remove(pdf, page, image_boxes[page_index], fonts, text=False, images=WHOLE,
                                       drawings=False, content=content)
            removal = Removal()
            if page_index in boxes:
                if image_removal is None:
                    contents[page_index] = content       # nothing has changed the page since it was read
                # a page whose images could not be removed is left for the fallback: it is half changed
                if image_removal is None or not image_removal.cannot:
                    removal = remove(pdf, page, boxes[page_index], fonts, text=text, images=images,
                                     drawings=drawings, share=share, content=contents.get(page_index))
            results[page_index] = PageResult(removal, image_removal)
        after = save_bytes(pdf)

        # 2. Check the pages that `remove` did not refuse.
        refused = {page_index: result.removal.cannot + (result.image_removal.cannot if result.image_removal else [])
                   for page_index, result in results.items()}
        checked = [page_index for page_index in results if not refused[page_index]]
        reasons_by_page = check_pages(
            original, after, {page_index: boxes.get(page_index, []) for page_index in checked}, words, share=share,
            image_boxes={page_index: image_boxes[page_index] for page_index in checked if page_index in image_boxes},
            image_places={page_index: results[page_index].image_removal.images_were
                          for page_index in checked if results[page_index].image_removal},
            contents=contents)
        for page_index, reasons in reasons_by_page.items():
            results[page_index].reasons = reasons
        for page_index, result in results.items():
            if refused[page_index]:
                result.reasons = [f"not removed: {reason}" for reason in sorted(set(refused[page_index]))]

        # 3. Flatten every page that was refused or failed a check.
        to_flatten = [page_index for page_index, result in results.items() if result.reasons]
        for page_index in to_flatten:
            if page_index in misplaced:
                black, page_labels = [visible_box(pdf.pages[page_index])], ()
            else:
                black = boxes.get(page_index, []) + image_boxes.get(page_index, [])
                page_labels = (labels or {}).get(page_index, ())
            results[page_index].labels = flatten(pdf, page_index, original, black, dpi=dpi, labels=page_labels)
            results[page_index].flattened = True
        return (save_bytes(pdf) if to_flatten else after), results
    finally:
        pdf.close()


def flatten(pdf: pikepdf.Pdf, page_index: int, original: bytes, boxes: list[Box], *,
            dpi: int = RASTERIZE_DPI, labels: Iterable[Label] = ()) -> list[str]:
    """Make page `page_index` of `pdf` a picture of the same page of `original` (the
    bytes `pdf` was opened from, before anything was changed), the boxes
    black. The page object stays, so what points at the page still does;
    everything it held is replaced. The caller saves `pdf` whole.

    `labels` are written over the picture as text, each where its box (in the
    user space of the page of `original`) is shown, turned as the label says
    on the page as displayed. Returns their text, the only text the page
    then holds."""
    labels = list(labels)
    pixels, size = picture(original, page_index, boxes, dpi=dpi)
    boxes_as_shown = _as_shown(original, page_index, [box for box, *_ in labels])
    height, width = pixels.shape[:2]
    image = pdf.make_stream(zlib.compress(pixels.tobytes()), Type=Name.XObject, Subtype=Name.Image, Width=width,
                            Height=height, ColorSpace=Name.DeviceRGB, BitsPerComponent=8, Filter=Name.FlateDecode)
    page = pdf.pages[page_index].obj
    for key in list(page.keys()):
        if key not in PICTURE_PAGE_KEEP:
            del page[key]
    w, h = size
    page["/MediaBox"] = Array([0, 0, w, h])
    page["/CropBox"] = Array([0, 0, w, h])       # set, so none is inherited from the page tree
    page["/Rotate"] = 0
    page["/Resources"] = Dictionary(XObject=Dictionary(ExpungePage=image))
    draw = f"q {plain_number(w)} 0 0 {plain_number(h)} 0 0 cm /ExpungePage Do Q"
    page["/Contents"] = pdf.make_stream(draw.encode())
    return write_labels(pdf, pdf.pages[page_index],
                        [(box, text, size, turn) for box, (_, text, size, turn) in zip(boxes_as_shown, labels)])


def _as_shown(data: bytes, page_index: int, boxes: list[Box]) -> list[Box]:
    """Boxes in the user space of page `page_index` of `data`, as the page
    shows them: in the user space of the flattened page (from its bottom
    left, in points), to a hundredth of a point."""
    if not boxes:
        return []
    doc = pdfium.PdfDocument(data)
    try:
        page = doc[page_index]
        width, height = page.get_size()
        hundredths = 100
        dx, dy = ctypes.c_int(), ctypes.c_int()
        shown = []
        for x0, y0, x1, y1 in boxes:
            xs, ys = [], []
            for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
                raw.FPDF_PageToDevice(page.raw, 0, 0, round(width * hundredths), round(height * hundredths), 0,
                                      x, y, ctypes.byref(dx), ctypes.byref(dy))
                xs.append(dx.value / hundredths)
                ys.append(height - dy.value / hundredths)
            shown.append((min(xs), min(ys), max(xs), max(ys)))
        page.close()
        return shown
    finally:
        doc.close()


def _wrapped(pdf: pikepdf.Pdf, page: pikepdf.Page) -> None:
    """The page's own content in q/Q, so what is written after it starts from
    the default graphics state; and a path the page built and never painted
    ended unpainted first (`0 0 m n`), or the first cover's fill would paint
    it too. A Q with no q before it does nothing in the page as it was, but
    would close the q put here: such a one is removed first."""
    depth, unmatched, instructions = 0, set(), pikepdf.parse_content_stream(page)
    for index, instruction in enumerate(instructions):
        operator = str(instruction.operator)
        if operator == "q":
            depth += 1
        elif operator == "Q" and depth:
            depth -= 1
        elif operator == "Q":
            unmatched.add(index)
    if unmatched:
        matched = [instruction for index, instruction in enumerate(instructions) if index not in unmatched]
        page.obj["/Contents"] = pdf.make_stream(pikepdf.unparse_content_stream(matched))
    page.contents_add(pdf.make_stream(b"q\n"), prepend=True)
    page.contents_add(pdf.make_stream(b"\n0 0 m n\n" + b"Q\n" * (depth + 1)), prepend=False)


def write_covers(pdf: pikepdf.Pdf, page: pikepdf.Page, boxes: list[Box]) -> None:
    """Black covers on a page that keeps its text, in its user space, each
    box grown by COVER_PAD on every side so that no edge of it shows: the
    page's content wrapped in q/Q first, the covers drawn last."""
    if not boxes:
        return
    _wrapped(pdf, page)
    lines = ["q 0 g"]
    for x0, y0, x1, y1 in boxes:
        left, bottom = plain_number(x0 - COVER_PAD), plain_number(y0 - COVER_PAD)
        width, height = plain_number(x1 - x0 + 2 * COVER_PAD), plain_number(y1 - y0 + 2 * COVER_PAD)
        lines.append(f"{left} {bottom} {width} {height} re f")
    lines.append("Q")
    page.contents_add(pdf.make_stream("\n".join(lines).encode()), prepend=False)


_HELVETICA: dict[str, float] = {}


def label_width(text: str, size: float) -> float:
    """How wide `text` is in Helvetica at font size `size`, from Adobe's
    widths for the font. A character Helvetica does not have counts as the
    "?" that is written in its place."""
    if not _HELVETICA:
        from pdfminer.fontmetrics import FONT_METRICS
        _HELVETICA.update(FONT_METRICS["Helvetica"][1])
        # three that WinAnsiEncoding has and the metrics leave out: the euro
        # is as wide as a digit, the other two are a space and a hyphen
        _HELVETICA.update({"\u20ac": _HELVETICA["0"], "\xa0": _HELVETICA[" "], "\xad": _HELVETICA["-"]})
    written = text.encode(LABEL_ENCODING, errors="replace").decode(LABEL_ENCODING)
    return sum(_HELVETICA.get(character, _HELVETICA["?"]) for character in written) * size / 1000


def write_labels(pdf: pikepdf.Pdf, page: pikepdf.Page, labels: Iterable[Label], unit: float = 1.0) -> list[str]:
    """Labels as white Helvetica text, each in its box (user space), for a
    page whose covers are already written. A label's text runs `turn` degrees
    anticlockwise (a quarter turn), centred along its box, with its baseline
    LABEL_BASELINE font sizes in from the edge the text hangs from. `unit`:
    the page's /UserUnit, by which a size in points is divided.

    The size and the fit are the caller's. A character Helvetica does not
    have is written as "?". Returns the labels' text as given."""
    labels = list(labels)
    if not labels:
        return []
    _wrapped(pdf, page)
    font = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica,
                                        Encoding=Name.WinAnsiEncoding))
    if not isinstance(page.obj.get("/Resources"), Dictionary):
        # inherited from the page tree: the page gets its own copy, or a font
        # added here would hide the rest
        inherited = page_resources(page)
        page.obj.Resources = Dictionary(dict(inherited.items())) if isinstance(inherited, Dictionary) else Dictionary()
    # a name of its own, the same every run (pikepdf's `prefix=` draws one at random)
    page_fonts = page.obj.Resources.get("/Font")
    taken = set(page_fonts.keys()) if isinstance(page_fonts, Dictionary) else set()
    candidates = (LABEL_FONT + (str(number) if number else "") for number in range(len(taken) + 1))
    name = next(candidate for candidate in candidates if candidate not in taken)
    page.add_resource(font, Name.Font, name)
    lines = ["q 1 g"]
    for (x0, y0, x1, y1), text, points, turn in labels:
        size = points / unit
        width = label_width(text, points) / unit
        from_edge = size * LABEL_BASELINE
        turn %= 360
        if turn == 0:
            x, y, matrix = x0 + ((x1 - x0) - width) / 2, y1 - from_edge, (1, 0, 0, 1)
        elif turn == 90:
            x, y, matrix = x0 + from_edge, y0 + ((y1 - y0) - width) / 2, (0, 1, -1, 0)
        elif turn == 180:
            x, y, matrix = x1 - ((x1 - x0) - width) / 2, y0 + from_edge, (-1, 0, 0, -1)
        else:
            x, y, matrix = x1 - from_edge, y1 - ((y1 - y0) - width) / 2, (0, -1, 1, 0)
        string = pikepdf.String(text.encode(LABEL_ENCODING, errors="replace"))
        shown = pikepdf.unparse_content_stream([([string], pikepdf.Operator("Tj"))]).decode("latin-1")
        placed = " ".join(plain_number(value) for value in (*matrix, x, y))
        lines.append(f"BT {name} {plain_number(size)} Tf {placed} Tm {shown} ET")
    lines.append("Q")
    page.contents_add(pdf.make_stream("\n".join(lines).encode("latin-1")), prepend=False)
    return [text for _, text, _, _ in labels]


def picture(data: bytes, page_index: int, boxes: list[Box], *,
            dpi: int = RASTERIZE_DPI) -> tuple[np.ndarray, tuple[float, float]]:
    """Page `page_index` of `data` as displayed, drawn by PDFium at `dpi`, RGB,
    each box (user space) painted black over every pixel it touches; and the
    page's size as displayed, in points."""
    doc = pdfium.PdfDocument(data)
    try:
        page = doc[page_index]
        size = page.get_size()
        scale = dpi / 72.0
        scale *= min(1.0, (MAX_PIXELS / max(1.0, size[0] * size[1] * scale * scale)) ** 0.5)
        width, height = max(1, round(size[0] * scale)), max(1, round(size[1] * scale))
        bitmap = pdfium.PdfBitmap.new_native(width, height, raw.FPDFBitmap_BGR, rev_byteorder=True)
        raw.FPDFBitmap_FillRect(bitmap.raw, 0, 0, width, height, 0xFFFFFFFF)
        raw.FPDF_RenderPageBitmap(bitmap.raw, page.raw, 0, 0, width, height, 0,
                                  raw.FPDF_ANNOT | raw.FPDF_REVERSE_BYTE_ORDER)
        pixels = np.array(bitmap.to_numpy())[:, :, :3].copy()
        for box in boxes:
            x0, y0, x1, y1 = _on_picture(page, width, height, box, COVER_PAD)
            pixels[y0:y1, x0:x1] = 0
        page.close()
        return pixels, size
    finally:
        doc.close()


def _on_picture(page, width: int, height: int, box: Box, pad: float) -> tuple[int, int, int, int]:
    """The pixels of the page's picture a box touches, grown by `pad` points on
    every side: columns x0..x1, rows y0..y1, the ends one past."""
    x0, y0, x1, y1 = box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad
    dx, dy = ctypes.c_int(), ctypes.c_int()
    xs, ys = [], []
    for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        raw.FPDF_PageToDevice(page.raw, 0, 0, width, height, 0, x, y, ctypes.byref(dx), ctypes.byref(dy))
        xs.append(dx.value)
        ys.append(dy.value)
    # PDFium rounds to whole pixels; one more on each side keeps a box's edge black
    return (max(0, min(xs) - 1), max(0, min(ys) - 1), min(width, max(xs) + 1), min(height, max(ys) + 1))


def plain_number(value: float) -> str:
    """A number as a content stream holds it: no trailing zeros."""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def save_bytes(pdf: pikepdf.Pdf) -> bytes:
    """The open PDF written whole, as bytes."""
    buffer = io.BytesIO()
    pdf.save(buffer)
    return buffer.getvalue()
