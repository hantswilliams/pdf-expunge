"""The checks every page must pass after `pdf_expunge.remove.remove`.

Each page with a box is judged on the file as saved, against
the file as it came in, by readers other than the one that removed:

  (a) read-back   pdfplumber reads the page's text
                  and finds none of the values that had to go;
  (b) picture     PDFium draws the page before and after, and away from the
                  boxes and from the glyphs that went the two pictures are
                  the same, with a pixel of slack; the glyphs that stay in
                  a text operator that lost one, which PDFium draws a
                  little differently, are still drawn;
  (c) under       PDFium finds nothing under a box: no character with its
                  middle there, no image with anything but one colour there,
                  no annotation touching it. A Type3 character is judged
                  by its origin, not its middle: PDFium's box for one
                  is the box its procedure declares, which can be far
                  larger than the glyph;
  (d) outside     the characters not under a box are the ones left, in the
                  same order, as pdfplumber's reader (pdfminer) reads them,
                  held to PLUMBER_PLACE_TOL of where they were; every
                  character PDFium reads afterwards is where it read one
                  before, or where a glyph that stayed was drawn; and
                  every character PDFium read before, spaces aside, is
                  still read there, unless a glyph that went was drawn
                  there (in a CID font, up to CID_ALONG_TOL along its
                  line). A Type3 glyph that paints nothing counts
                  as a space.

A box may be for pictures only (`pictures`): the images it touches went
whole and the text under it stays, as when a scan behind a letter is taken
out. Under such a box (c) looks for images alone, and (b) also leaves out
where those images were (`cleared`); (d) still holds every character.

A page that fails any check, or on which a check cannot run,
is made a picture of the original (`pdf_expunge.flatten`). The reasons say
which check failed and how often; they never hold text from the page.
"""
from __future__ import annotations

import ctypes
import functools
import io
import logging
from collections.abc import Iterable

import numpy as np
import pdfplumber
import pikepdf
import pypdfium2 as pdfium
from pdfminer.converter import PDFPageAggregator
from pdfminer.pdffont import PDFCIDFont, PDFType3Font
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pypdfium2 import raw

from .content import Fonts, layout, visible_box
from .images import touches
from .remove import UNDER, Box, under

PICTURE_SCALE = 1.0        # (b): PDFium draws the page at 72 to the inch
PICTURE_MARGIN = 3         # (b): pixels left out around each box and each glyph that went
PICTURE_GREY = 24          # (b): a pixel changed by this much or less is the same
# (b): pixels that may differ away from the boxes. Not a share of the page: one
# word dropped is a few hundred pixels of a letter page at 72 to the inch.
PICTURE_PIXELS = 0
# (b): of the pixels of the glyphs that stay in a text operator that lost one,
# the share that may differ, and the fewest always allowed. Redrawn, such a
# glyph changes at an edge; gone, it changes in all its ink.
REDRAWN_SHARE = 0.10
REDRAWN_PIXELS = 2
PLUMBER_PLACE_TOL = 2.0    # (d), points: pdfminer does not add the character spacing after an
#                            operator's last glyph, so it sees the rest of a line move by it
#                            when an operator goes whole
ORIGIN_TOL = 0.25          # (d), points: PDFium keeps widths as whole thousandths
# (d), points: where a glyph of a CID font went, PDFium may read it
# up to this much further along the line than the layout draws it (0.5 as a
# rule, rarely 0.75); across the line, ORIGIN_TOL as for any
# font. Measured, not traced in PDFium.
CID_ALONG_TOL = 0.75


def quiet_pdfminer(function):
    """Without pdfminer's warnings, which can quote the document."""
    @functools.wraps(function)
    def run(*args, **kw):
        log = logging.getLogger("pdfminer")
        level = log.level
        log.setLevel(logging.ERROR)
        try:
            return function(*args, **kw)
        finally:
            log.setLevel(level)
    return run


@quiet_pdfminer
def check_pages(before: bytes, after: bytes, boxes: dict[int, list[Box]],
                gone: dict[int, Iterable[str]] | None = None, *, share: float = UNDER,
                pictures: dict[int, list[Box]] | None = None,
                cleared: dict[int, list[Box]] | None = None,
                layouts: dict | None = None) -> dict[int, list[str]]:
    """Every page in `boxes` (0-based, PDF user space), judged by the four
    checks: the page's failures, an empty list when it passes. `before` is the
    file `remove` was given, `after` the file as saved. `gone` holds, per page,
    the values (a) looks for; a page with none skips (a). `share` is what was
    given to `remove`. `pictures`: per page, the boxes whose pictures alone
    went, and `cleared`, where those pictures were. `layouts`: per page, its
    layout in `before` as the caller read it already (`content.layout`
    with `before`'s fonts); the rest are read here."""
    pictures, cleared = pictures or {}, cleared or {}
    boxes = {i: list(boxes.get(i, ())) for i in sorted(set(boxes) | set(pictures))}
    pages = sorted(boxes)
    spare = {i: list(pictures.get(i, ())) + list(cleared.get(i, ())) for i in pages}
    seen = {i: boxes[i] + list(pictures.get(i, ())) for i in pages}
    out: dict[int, list[str]] = {i: [] for i in pages}
    readers = {}
    for name, read in (("layout", lambda: _layouts(before, pages, boxes, share, layouts or {})),
                       ("pdfminer before", lambda: pdfminer_chars(before, pages)),
                       ("pdfminer after", lambda: pdfminer_chars(after, pages)),
                       ("PDFium before", lambda: _pdfium(before, pages, boxes, pictures=True)),
                       ("PDFium after", lambda: _pdfium(after, pages, boxes, pictures=True, judge=True,
                                                        images=seen))):
        try:
            readers[name] = read()
        except Exception as e:      # a reader that cannot run fails every page it was to read
            for i in pages:
                out[i].append(f"{name} could not read the file ({type(e).__name__})")
    if gone:
        try:
            for i, n in _read_back(after, {i: v for i, v in gone.items() if i in out}).items():
                if n:
                    out[i].append(f"(a) {n} removed value(s) still in the page's text")
        except Exception as e:
            for i in gone:
                if i in out:
                    out[i].append(f"(a) could not run ({type(e).__name__})")
    if len(readers) < 5:
        return out
    lay, pm0, pm1, pd0, pd1 = (readers[k] for k in ("layout", "pdfminer before", "pdfminer after",
                                                    "PDFium before", "PDFium after"))
    for i in pages:
        for check in (_picture, _under, _outside):
            try:
                out[i] += check(i, boxes[i], {**lay[i], "spare": spare[i]}, pm0[i], pm1[i], pd0[i], pd1[i])
            except Exception as e:
                out[i].append(f"{check.__doc__.split(':')[0]} could not run ({type(e).__name__})")
    return out


# ---- the checks ---------------------------------------------------------------------------------

def _picture(i, boxes, lay, pm0, pm1, pd0, pd1) -> list[str]:
    """(b): the page's picture away from the boxes"""
    if pd0["picture"].shape != pd1["picture"].shape:
        return ["(b) the page is drawn at another size"]
    before, after, origin = pd0["picture"], pd1["picture"], pd0["origin"]
    redrawn = [b for cells in lay["redrawn"] for b in cells]
    differs = _differs(before, after)
    n = changed_pixels(before, after, boxes + lay["spare"] + lay["went"] + redrawn, origin, differs=differs)
    out = [f"(b) {n} pixel(s) changed away from the boxes"] if n > PICTURE_PIXELS else []
    # the glyphs left out above: an operator's are judged together, a pixel of the picture being a tenth of a glyph
    differs = differs & ~_cover(before.shape, boxes + lay["spare"] + lay["went"], origin, PICTURE_MARGIN)
    lost = 0
    for cells in lay["redrawn"]:
        cell = _cover(before.shape, cells, origin, 1)
        lost += int((differs & cell).sum()) > max(REDRAWN_PIXELS, REDRAWN_SHARE * int(cell.sum()))
    if lost:
        out.append(f"(b) {lost} text operator(s) that lost a glyph no longer draw the rest as before")
    return out


def _under(i, boxes, lay, pm0, pm1, pd0, pd1) -> list[str]:
    """(c): what PDFium finds under a box"""
    out = []
    # a character at a Type3 glyph of the page, and at no other font's: by its
    # origin, which must not be one a Type3 glyph that went was drawn at
    glyphs, goes = lay["glyphs"], lay["goes"]
    type3 = [isinstance(getattr(g, "font", None), PDFType3Font) for g in glyphs]
    n = 0
    if any(type3):
        of_type3 = _near([g.origin for g, t in zip(glyphs, type3) if t])
        of_others = _near([g.origin for g, t in zip(glyphs, type3) if not t])
        went = _near([g.origin for g, t, gone in zip(glyphs, type3, goes) if t and gone])
        for origin, middle in pd1["chars"]:
            if origin is not None and of_type3(*origin) and not of_others(*origin):
                n += went(*origin)
            elif middle is not None:
                n += _inside(middle, boxes)
    else:
        n = sum(_inside(pt, boxes) for pt in pd1["middles"])
    if n:
        out.append(f"(c) PDFium reads {n} character(s) under a box")
    out += [f"(c) {why}" for why in pd1["images"]]
    if pd1["annotations"]:
        out.append(f"(c) {pd1['annotations']} annotation(s) touch a box")
    return out


def _outside(i, boxes, lay, pm0, pm1, pd0, pd1) -> list[str]:
    """(d): the text outside the boxes"""
    glyphs, goes = lay["glyphs"], lay["goes"]
    if len(pm0) != len(glyphs) or any(cid != g.cid for (_, cid), g in zip(pm0, glyphs)):
        return ["(d) could not run (pdfminer and the layout disagree on the page before)"]
    stay = [c for c, gone in zip(pm0, goes) if not gone]
    if [cid for _, cid in stay] != [cid for _, cid in pm1]:
        lost = len(stay) - len(pm1)
        return [f"(d) pdfminer reads other characters outside the boxes ({len(stay)} expected, {len(pm1)} read"
                + (f", {lost} missing)" if lost > 0 else ")")]
    out = []
    moved = sum(max(abs(a - b) for a, b in zip(was, now)) > PLUMBER_PLACE_TOL for (was, _), (now, _) in zip(stay, pm1))
    if moved:
        out.append(f"(d) pdfminer reads {moved} character(s) more than {PLUMBER_PLACE_TOL:g} pt from where they were")
    there = _near(pd0["origins"] + [g.origin for g, gone in zip(glyphs, goes) if not gone])
    strays = sum(not there(x, y) for x, y in pd1["origins"])
    if strays:
        out.append(f"(d) PDFium reads {strays} character(s) where none was before")
    there = _near(pd1["origins"] + [g.origin for g, gone in zip(glyphs, goes) if gone])
    went_cid = _along([g for g, gone in zip(glyphs, goes) if gone and isinstance(getattr(g, "font", None), PDFCIDFont)])
    # a Type3 glyph that paints nothing is a space PDFium cannot know for one
    blank = _near([g.origin for g in glyphs if getattr(g, "blank", False)])
    drawn = _near([g.origin for g in glyphs if not getattr(g, "blank", False)])
    lost = sum(not (there(x, y) or went_cid(x, y) or (blank(x, y) and not drawn(x, y))) for x, y in pd0["inked"])
    if lost:
        out.append(f"(d) PDFium no longer reads {lost} character(s) outside the boxes")
    return out


def _read_back(after: bytes, gone: dict[int, Iterable[str]]) -> dict[int, int]:
    """(a): per page, how
    many of the values are found in its text, ignoring case."""
    out = {}
    with pdfplumber.open(io.BytesIO(after)) as doc:
        for i, values in gone.items():
            text = (doc.pages[i].extract_text() or "").lower() if i < len(doc.pages) else ""
            out[i] = sum(1 for v in set(values) if v and v.lower() in text)
    return out


def text_away_from(data: bytes, boxes: dict[int, list[Box]]) -> dict[int, list[str]]:
    """Per page in `boxes`, its text without the characters under a box, as
    PDFium reads it and, where it can, as pdfminer does."""
    out: dict[int, list[str]] = {}
    if not boxes:
        return out
    x, y = ctypes.c_double(), ctypes.c_double()
    sides = [ctypes.c_double() for _ in range(4)]
    with pdfium.PdfDocument(data) as doc:
        for i, page_boxes in boxes.items():
            tp = doc[i].get_textpage()
            text = []
            for ci in range(raw.FPDFText_CountChars(tp.raw)):
                spots = []
                if raw.FPDFText_GetCharBox(tp.raw, ci, *map(ctypes.byref, sides)):
                    left, right, bottom, top = (v.value for v in sides)
                    spots.append(((left + right) / 2, (bottom + top) / 2))
                # the box PDFium gives a Type3 character can be far from it
                if raw.FPDFText_GetCharOrigin(tp.raw, ci, ctypes.byref(x), ctypes.byref(y)):
                    spots.append((x.value, y.value))
                if not any(_inside(spot, page_boxes) for spot in spots):
                    text.append(chr(raw.FPDFText_GetUnicode(tp.raw, ci)))
            out[i] = ["".join(text)]
    for i, page_boxes in boxes.items():
        try:
            chars = pdfminer_chars(data, [i], text=True)[i]
        except Exception:       # often why the page became a picture; PDFium, which drew it, has read it
            continue
        # one of no width stands where pdfminer could not place it: a font without
        # widths would have every letter at the first one, in no box
        out[i].append("".join(t for (x0, y0, x1, y1), t in chars
                              if x1 > x0 and y1 > y0 and not _inside(((x0 + x1) / 2, (y0 + y1) / 2), page_boxes)))
    return out


# ---- readers -------------------------------------------------------------------------------------

def _layouts(data: bytes, pages: list[int], boxes: dict[int, list[Box]], share: float,
             given: dict | None = None) -> dict[int, dict]:
    """Per page, from the file before: every glyph in drawing order (the order
    pdfminer reads them in), which of them are under a box, the cells of the
    glyphs that went, and, per text operator that lost a glyph, the cells of
    the glyphs that stay in it. PDFium draws those a little differently once
    the operator is rewritten, before the cut as well as after it, though it
    reads every one at the same place (measured, not traced
    in PDFium's code): (b) judges them apart, by how much of them changed,
    and (d) holds them to their place. `given`: layouts read already."""
    given = given or {}
    pdf = fonts = None
    try:
        out = {}
        for i in pages:
            content = given.get(i)
            if content is None:
                if pdf is None:
                    pdf, fonts = pikepdf.open(io.BytesIO(data)), Fonts(data)
                content = layout(pdf.pages[i], fonts)
            glyphs = list(content.all_glyphs())
            goes = [under(g, boxes[i], share) for g in glyphs]
            out[i] = {"glyphs": glyphs, "goes": goes, "went": [g.bbox for g, gone in zip(glyphs, goes) if gone],
                      "redrawn": _redrawn(content, boxes[i], share,
                                          {id(g): gone for g, gone in zip(glyphs, goes)})}
        return out
    finally:
        if pdf is not None:
            pdf.close()


def _redrawn(content, boxes: list[Box], share: float, known: dict[int, bool] | None = None) -> list[list[Box]]:
    """Per text operator that loses a glyph, here and in every form drawn, the
    cells of the glyphs that stay in it. `known`: whether each glyph goes,
    by `id`, when the caller worked it out already."""
    known = known or {}
    goes = [known[id(g)] if id(g) in known else under(g, boxes, share) for g in content.glyphs]
    cut = {g.instruction_index for g, gone in zip(content.glyphs, goes) if gone}
    stay: dict[int, list[Box]] = {}
    for g, gone in zip(content.glyphs, goes):
        if g.instruction_index in cut and not gone:
            stay.setdefault(g.instruction_index, []).append(g.bbox)
    out = list(stay.values())
    for use in content.forms:
        out += _redrawn(use.content, boxes, share, known)
    return out


def pdfminer_chars(data: bytes, pages: list[int], *, text: bool = False) -> dict[int, list[tuple]]:
    """Per page: (bbox, cid), or with `text` (bbox, what it reads as), of every character pdfminer draws, in drawing
    order, in PDF user space (/Rotate left aside)."""
    class Device(PDFPageAggregator):
        def begin_page(self, page, ctm):
            self.chars = []
            super().begin_page(page, ctm)

        def render_char(self, matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate):
            adv = super().render_char(matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate)
            char = self.cur_item._objs[-1]
            self.chars.append((char.bbox, char.get_text() if text else cid))
            return adv

    rm = PDFResourceManager(caching=True)
    dev = Device(rm, laparams=None)
    interp = PDFPageInterpreter(rm, dev)
    out = {}
    for i, page in zip(sorted(pages), PDFPage.get_pages(io.BytesIO(data), pagenos=set(pages))):
        x0, y0 = float(page.mediabox[0]), float(page.mediabox[1])
        page.rotate = 0
        interp.process_page(page)
        out[i] = [((b[0] + x0, b[1] + y0, b[2] + x0, b[3] + y0), cid) for b, cid in dev.chars]
    if len(out) != len(pages):
        raise ValueError("pdfminer did not read every page")
    return out


def _pdfium(data: bytes, pages: list[int], boxes: dict[int, list[Box]], *, pictures: bool = False,
            judge: bool = False, images: dict[int, list[Box]] | None = None) -> dict[int, dict]:
    """Per page, as PDFium reads it: the origin and the middle of every
    character it reads from the content (`inked`: the origins of those that
    are not spaces; `chars`: each one's origin and middle together), and (`pictures`) the page drawn grey,
    not turned, with where its top left corner is in user space. `judge`: also
    what is left under the boxes in annotations, and in images under `images`
    (the boxes when not given)."""
    doc = pdfium.PdfDocument(data)
    x, y = ctypes.c_double(), ctypes.c_double()
    left, right, bottom, top = (ctypes.c_double() for _ in range(4))
    out = {}
    # PDFium answers US Letter for a page whose size is set in the page tree
    sizes = pikepdf.open(io.BytesIO(data)) if pictures else None
    try:
        for i in pages:
            page = doc[i]
            tp = page.get_textpage()
            origins, middles, inked, chars = [], [], [], []
            for ci in range(raw.FPDFText_CountChars(tp.raw)):
                if raw.FPDFText_IsGenerated(tp.raw, ci) == 1:
                    continue
                origin = middle = None
                if raw.FPDFText_GetCharOrigin(tp.raw, ci, ctypes.byref(x), ctypes.byref(y)):
                    origin = (x.value, y.value)
                    origins.append((x.value, y.value))
                    # PDFium drops a space that comes to stand beside another once a word between them is gone
                    if not chr(raw.FPDFText_GetUnicode(tp.raw, ci)).isspace():
                        inked.append(origins[-1])
                if raw.FPDFText_GetCharBox(tp.raw, ci, ctypes.byref(left), ctypes.byref(right), ctypes.byref(bottom),
                                           ctypes.byref(top)):
                    middle = ((left.value + right.value) / 2, (bottom.value + top.value) / 2)
                    middles.append(middle)
                chars.append((origin, middle))
            tp.close()
            got = {"origins": origins, "middles": middles, "inked": inked, "chars": chars}
            if pictures:
                px = page.render(scale=PICTURE_SCALE, rotation=(360 - page.get_rotation()) % 360,
                                 grayscale=True, draw_annots=False).to_numpy()
                got["picture"] = (px[..., 0] if px.ndim == 3 else px).copy()
                box = visible_box(sizes.pages[i])
                got["origin"] = (box[0], box[3])
            if judge:
                got["images"] = _images_under(page, (images or boxes)[i])
                got["annotations"] = _annotations_touching(page, boxes[i])
            out[i] = got
            page.close()
    finally:
        doc.close()
        if sizes is not None:
            sizes.close()
    return out


def _images_under(page, boxes: list[Box]) -> list[str]:
    """What is wrong with the images under the boxes: an image drawn there
    whose samples wholly under a box are not one colour (or, when only one
    is, not white), or one under a box that cannot be judged (drawn at a
    slant, or that PDFium cannot read)."""
    mixed = slanted = unread = 0
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE]):
        m, up = obj.get_matrix(), obj.container
        while up is not None:
            m, up = m.multiply(up.get_matrix()), up.container
        a, b, c, d, e, f = m.get()
        det = a * d - b * c
        if abs(det) < 1e-12 or not touches((a, b, c, d, e, f), boxes):
            continue
        upright = abs(b) + abs(c) < 1e-9
        if not upright and min(abs(a), abs(b)) > 0.01 * max(abs(a), abs(b)):
            slanted += 1
            continue
        try:
            px = np.array(obj.get_bitmap(render=False).to_numpy())
        except Exception:
            unread += 1
            continue
        h, w = px.shape[:2]
        for x0, y0, x1, y1 in boxes:
            corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
            us = sorted((d * (cx - e) - c * (cy - f)) / det for cx, cy in corners)
            vs = sorted((a * (cy - f) - b * (cx - e)) / det for cx, cy in corners)
            # the samples wholly inside the box's own shape in the image, which a small slant makes a little smaller
            (u0, u1), (v0, v1), pad = (us[1], us[2]), (vs[1], vs[2]), 0 if upright else 2
            gx0, gx1 = max(0, int(np.ceil(u0 * w)) + pad), min(w, int(np.floor(u1 * w)) - pad)
            gy0, gy1 = max(0, int(np.ceil((1 - v1) * h)) + pad), min(h, int(np.floor((1 - v0) * h)) - pad)
            if gx1 > gx0 and gy1 > gy0:
                part = px[gy0:gy1, gx0:gx1].reshape(-1, px.shape[2] if px.ndim == 3 else 1)
                # one sample is always one colour: it must then be the paper the hole is
                if (part.max(axis=0) != part.min(axis=0)).any() or (len(part) == 1 and (part != 255).any()):
                    mixed += 1
                    break
    return ([f"{mixed} image(s) show something under a box"] if mixed else []) \
        + ([f"{slanted} image(s) at a slant under a box, not judged"] if slanted else []) \
        + ([f"{unread} image(s) under a box that PDFium cannot read"] if unread else [])


def _annotations_touching(page, boxes: list[Box]) -> int:
    """Annotations whose rectangle touches a box. A link over a removed address
    still holds it; a note, its text."""
    n = 0
    rect = raw.FS_RECTF()
    for k in range(raw.FPDFPage_GetAnnotCount(page.raw)):
        annot = raw.FPDFPage_GetAnnot(page.raw, k)
        if not annot:
            continue
        try:
            if raw.FPDFAnnot_GetRect(annot, ctypes.byref(rect)):
                ax0, ax1 = sorted((rect.left, rect.right))
                ay0, ay1 = sorted((rect.bottom, rect.top))
                n += any(ax0 < b[2] and b[0] < ax1 and ay0 < b[3] and b[1] < ay1 for b in boxes)
        finally:
            raw.FPDFPage_CloseAnnot(annot)
    return n


def changed_pixels(before: np.ndarray, after: np.ndarray, boxes: list[Box], origin: tuple[float, float], *,
                   differs: np.ndarray | None = None) -> int:
    """How many pixels of the picture away from `boxes` (PICTURE_MARGIN clear of
    them) are not the same before and after. A pixel counts only when no pixel
    next to its place in the other picture is like it: PDFium sets each glyph
    of a text operator on whole pixels counted from the operator's first
    glyph, so when that glyph goes the rest can be drawn a pixel over, though
    it reads them at the same place to a hundredth of a point. `differs`:
    `_differs(before, after)`, when the caller has it already."""
    if differs is None:
        differs = _differs(before, after)
    return int((differs & ~_cover(before.shape, boxes, origin, PICTURE_MARGIN)).sum())


def _differs(before: np.ndarray, after: np.ndarray) -> np.ndarray:
    """Pixels of `before` unlike every pixel of `after` at their place or
    next to it (by more than PICTURE_GREY): the nine places compared one
    shift at a time."""
    around = np.pad(after, 1, mode="edge").astype(np.int16)
    was = before.astype(np.int16)
    h, w = was.shape
    least = None
    for dy in range(3):
        for dx in range(3):
            d = np.abs(around[dy:dy + h, dx:dx + w] - was)
            least = d if least is None else np.minimum(least, d, out=least)
    return least > PICTURE_GREY


def _cover(shape: tuple[int, int], boxes: list[Box], origin: tuple[float, float], m: int) -> np.ndarray:
    """The pixels of the picture `boxes` touch, with `m` more around each."""
    left, top = origin
    k = PICTURE_SCALE
    out = np.zeros(shape, dtype=bool)
    for x0, y0, x1, y1 in boxes:
        out[max(0, int((top - y1) * k) - m):max(0, int((top - y0) * k) + m + 1),
            max(0, int((x0 - left) * k) - m):max(0, int((x1 - left) * k) + m + 1)] = True
    return out


def _inside(pt, boxes: list[Box]) -> bool:
    return any(b[0] <= pt[0] <= b[2] and b[1] <= pt[1] <= b[3] for b in boxes)


def _along(glyphs):
    """A lookup: was one of `glyphs` drawn within CID_ALONG_TOL of (x, y)
    along its own line and ORIGIN_TOL across it?"""
    grid: dict[tuple[int, int], list] = {}
    for g in glyphs:
        grid.setdefault((int(g.origin[0] // 1.0), int(g.origin[1] // 1.0)), []).append(g)

    def has(x: float, y: float) -> bool:
        cx, cy = int(x // 1.0), int(y // 1.0)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for g in grid.get((cx + dx, cy + dy), ()):
                    # the glyph's own up, from its cell; along the line is a quarter turn clockwise
                    ux, uy = g.quad[3][0] - g.quad[0][0], g.quad[3][1] - g.quad[0][1]
                    n = (ux * ux + uy * uy) ** 0.5
                    if not n:
                        continue
                    ux, uy = ux / n, uy / n
                    ex, ey = x - g.origin[0], y - g.origin[1]
                    if abs(ex * uy - ey * ux) <= CID_ALONG_TOL and abs(ex * ux + ey * uy) <= ORIGIN_TOL:
                        return True
        return False
    return has


def _near(points: list[tuple[float, float]]):
    """A lookup: is any of `points` within ORIGIN_TOL of (x, y)?"""
    cell = 0.25
    grid: dict[tuple[int, int], list] = {}
    for p in points:
        grid.setdefault((int(p[0] // cell), int(p[1] // cell)), []).append(p)

    def has(x: float, y: float) -> bool:
        cx, cy = int(x // cell), int(y // cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for px, py in grid.get((cx + dx, cy + dy), ()):
                    if abs(px - x) <= ORIGIN_TOL and abs(py - y) <= ORIGIN_TOL:
                        return True
        return False
    return has
