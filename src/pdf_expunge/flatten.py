"""Pages the redactor cannot vouch for become a picture of the original.

A page `pdf_expunge.remove.remove` refuses, or one that fails a check of
`pdf_expunge.verify`, is drawn by PDFium from the file as it came in, never
from the half-changed page, with every box painted solid black over the
picture, and the page then holds that picture and nothing else: the page as
displayed (CropBox, /Rotate applied), at RASTERIZE_DPI, written without loss.

`redact_pages` is the whole round: remove, save, check, flatten what must
be, save again. Nothing is drawn over the boxes of the pages that kept
their text: that cover is the caller's, and `write_covers` writes it.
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

from .content import Fonts, layout, visible_box
from .remove import PIXELS, UNDER, WHOLE, Box, Removal, remove
from .verify import check_pages

RASTERIZE_DPI = 150
MAX_PIXELS = 50_000_000    # of one page's picture (A0 at 150 dpi is 35 million): a larger page is drawn coarser
COVER_PAD = 0.5            # points: a cover reaches this far outside its box, so no edge shows
# What a flattened page keeps of its dictionary. The rest went with its
# content: annotations, actions, thumbnail, private data, structure, beads.
PAGE_KEYS = ("/Type", "/Parent")
PLACE_TOL = 0.5            # points: how far the caller's whole page may be from the page's visible box
MISPLACED = "the boxes are not where the page is"
NOT_PARSED = "drawing instructions that cannot be read"


@dataclass
class PageResult:
    """What became of one page with a box."""
    removal: Removal
    pictures: Removal | None = None                    # what the boxes for pictures alone took out
    failed: list[str] = field(default_factory=list)   # why it was flattened: what remove refused, or the checks
    flattened: bool = False


def redact_pages(original: bytes, boxes: dict[int, list[Box]], *, gone: dict[int, Iterable[str]] | None = None,
                 text: bool = True, images: str = PIXELS, drawings: bool = True, share: float = UNDER,
                 dpi: int = RASTERIZE_DPI,
                 pictures: dict[int, list[Box]] | None = None,
                 page_boxes: dict[int, Box] | None = None) -> tuple[bytes, dict[int, PageResult]]:
    """Take what is under `boxes` (0-based page -> PDF user space) out of the
    file `original`, check every page with a box, and flatten from `original`
    each page that was refused or failed a check. `gone`: per page, the
    values check (a) must not find. `pictures`: per page, boxes under which
    only the images go, each whole, before `boxes` are seen to. Returns the
    file as saved and what became of each page with a box. A flattened page
    has every box of both kinds black.

    `page_boxes`: per page, the whole page as the caller's conversion to user
    space places it. Where that is not the page's visible box (`visible_box`)
    to PLACE_TOL, the caller's boxes are not where it means them either: the
    page is burned whole, a black picture with nothing on it, since no box
    placed on it can be trusted, in the picture either."""
    pictures = {i: list(b) for i, b in (pictures or {}).items() if b}
    boxes = {i: list(b) for i, b in boxes.items() if b}
    pdf = pikepdf.open(io.BytesIO(original))
    try:
        fonts = Fonts(original)
        results = {}
        misplaced = {i for i, box in (page_boxes or {}).items()
                     if max(abs(a - b) for a, b in zip(box, visible_box(pdf.pages[i]))) > PLACE_TOL}
        # each page's layout as `remove` reads it from `original`, for the
        # checks, which read the same page of the same bytes
        layouts = {}
        for i in sorted(set(boxes) | set(pictures)):
            if i in misplaced:
                results[i] = PageResult(Removal(cannot=[MISPLACED]))
                continue
            try:
                content = layout(pdf.pages[i], fonts)
            except Exception:       # damaged: PDFium may still draw it
                results[i] = PageResult(Removal(cannot=[NOT_PARSED]))
                continue
            first = (remove(pdf, pdf.pages[i], pictures[i], fonts, text=False, images=WHOLE, drawings=False,
                            content=content)
                     if i in pictures else None)
            if i in boxes and first is None:
                layouts[i] = content
            # a page whose pictures would not go is left for the fallback: it is half changed
            rest = (remove(pdf, pdf.pages[i], boxes[i], fonts, text=text, images=images, drawings=drawings,
                           share=share, content=layouts.get(i)) if i in boxes and not (first and first.cannot)
                    else Removal())
            results[i] = PageResult(rest, first)
        after = _save(pdf)
        refused = {i: r.removal.cannot + (r.pictures.cannot if r.pictures else []) for i, r in results.items()}
        checked = [i for i in results if not refused[i]]
        for i, failures in check_pages(
                original, after, {i: boxes.get(i, []) for i in checked}, gone, share=share,
                image_boxes={i: pictures[i] for i in checked if i in pictures},
                image_places={i: results[i].pictures.images_were for i in checked if results[i].pictures},
                contents=layouts).items():
            results[i].failed = failures
        for i, r in results.items():
            if refused[i]:
                r.failed = [f"not removed: {why}" for why in sorted(set(refused[i]))]
        bad = [i for i, r in results.items() if r.failed]
        for i in bad:
            flatten(
                pdf, i, original,
                [visible_box(pdf.pages[i])] if i in misplaced else boxes.get(i, []) + pictures.get(i, []),
                dpi=dpi)
            results[i].flattened = True
        return (_save(pdf) if bad else after), results
    finally:
        pdf.close()


def flatten(pdf: pikepdf.Pdf, index: int, original: bytes, boxes: list[Box], *, dpi: int = RASTERIZE_DPI) -> None:
    """Make page `index` of `pdf` a picture of page `index` of `original` (the
    bytes `pdf` was opened from, before anything was changed), the boxes
    black. The page object stays, so what points at the page still does;
    everything it held is replaced. The caller saves `pdf` whole."""
    px, size = picture(original, index, boxes, dpi=dpi)
    height, width = px.shape[:2]
    image = pdf.make_stream(zlib.compress(px.tobytes()), Type=Name.XObject, Subtype=Name.Image, Width=width,
                            Height=height, ColorSpace=Name.DeviceRGB, BitsPerComponent=8, Filter=Name.FlateDecode)
    page = pdf.pages[index].obj
    for key in list(page.keys()):
        if key not in PAGE_KEYS:
            del page[key]
    w, h = size
    page["/MediaBox"] = Array([0, 0, w, h])
    page["/CropBox"] = Array([0, 0, w, h])       # set, so none is inherited from the page tree
    page["/Rotate"] = 0
    page["/Resources"] = Dictionary(XObject=Dictionary(ExpungePage=image))
    page["/Contents"] = pdf.make_stream(f"q {_n(w)} 0 0 {_n(h)} 0 0 cm /ExpungePage Do Q".encode())


def _wrapped(pdf: pikepdf.Pdf, page: pikepdf.Page) -> None:
    """The page's own content in q/Q, so what is written after it starts from
    the default graphics state; and a path the page built and never painted
    ended unpainted first (`0 0 m n`), or the first cover's fill would paint
    it too. A Q with no q before it does nothing in the page as it was, but
    would close the q put here: such a one is taken out first."""
    depth, spare, content = 0, set(), pikepdf.parse_content_stream(page)
    for k, ins in enumerate(content):
        op = str(ins.operator)
        if op == "q":
            depth += 1
        elif op == "Q" and depth:
            depth -= 1
        elif op == "Q":
            spare.add(k)
    if spare:
        page.obj["/Contents"] = pdf.make_stream(
            pikepdf.unparse_content_stream([ins for k, ins in enumerate(content) if k not in spare]))
    page.contents_add(pdf.make_stream(b"q\n"), prepend=True)
    page.contents_add(pdf.make_stream(b"\n0 0 m n\n" + b"Q\n" * (depth + 1)), prepend=False)


def write_covers(pdf: pikepdf.Pdf, page: pikepdf.Page, boxes: list[Box]) -> None:
    """Black covers on a page that keeps its text, in its user space, each
    box grown by COVER_PAD on every side so that no edge of it shows: the
    page's content wrapped in q/Q first, the covers drawn last."""
    if not boxes:
        return
    _wrapped(pdf, page)
    ops = ["q 0 g"] + [f"{_n(x0 - COVER_PAD)} {_n(y0 - COVER_PAD)} {_n(x1 - x0 + 2 * COVER_PAD)} "
                       f"{_n(y1 - y0 + 2 * COVER_PAD)} re f" for x0, y0, x1, y1 in boxes] + ["Q"]
    page.contents_add(pdf.make_stream("\n".join(ops).encode()), prepend=False)


def picture(data: bytes, index: int, boxes: list[Box], *,
            dpi: int = RASTERIZE_DPI) -> tuple[np.ndarray, tuple[float, float]]:
    """Page `index` of `data` as displayed, drawn by PDFium at `dpi`, RGB, each
    box (user space) painted black over every pixel it touches; and the
    page's size as displayed, in points."""
    doc = pdfium.PdfDocument(data)
    try:
        page = doc[index]
        size = page.get_size()
        scale = dpi / 72.0
        scale *= min(1.0, (MAX_PIXELS / max(1.0, size[0] * size[1] * scale * scale)) ** 0.5)
        width, height = max(1, round(size[0] * scale)), max(1, round(size[1] * scale))
        bitmap = pdfium.PdfBitmap.new_native(width, height, raw.FPDFBitmap_BGR, rev_byteorder=True)
        raw.FPDFBitmap_FillRect(bitmap.raw, 0, 0, width, height, 0xFFFFFFFF)
        raw.FPDF_RenderPageBitmap(bitmap.raw, page.raw, 0, 0, width, height, 0,
                                  raw.FPDF_ANNOT | raw.FPDF_REVERSE_BYTE_ORDER)
        px = np.array(bitmap.to_numpy())[:, :, :3].copy()
        for box in boxes:
            x0, y0, x1, y1 = _on_picture(page, width, height, box, COVER_PAD)
            px[y0:y1, x0:x1] = 0
        page.close()
        return px, size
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


def _n(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".")


def _save(pdf: pikepdf.Pdf) -> bytes:
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()
