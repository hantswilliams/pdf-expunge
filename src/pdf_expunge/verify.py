"""The checks every page must pass after `pdf_expunge.remove.remove`.

Each page with a box is judged on the file as saved, against
the file as it came in, by readers other than the one that removed:

  (a) read-back   pdfplumber reads the page's text
                  and finds none of the words that had to be removed;
  (b) rendering   PDFium draws the page before and after, and away from the
                  boxes and from the removed glyphs the two renderings are
                  the same, with a pixel of slack; the glyphs kept in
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
                  before, or where a kept glyph was drawn; and
                  every character PDFium read before, spaces aside, is
                  still read there, unless a removed glyph was drawn
                  there (in a CID font, up to CID_ALONG_TOL along its
                  line). A Type3 glyph that paints nothing counts
                  as a space.

A box may be for images only (`image_boxes`): the images it touches are
removed whole and the text under it is kept, as when a scan behind a letter
is removed. Under such a box (c) looks for images alone, and (b) also leaves
out where those images were (`image_places`); (d) still holds every character.

A page that fails any check, or on which a check cannot run,
is made a picture of the original (`pdf_expunge.flatten`). The reasons say
which check failed and how often; they never hold text from the page.

Words used here: a "glyph" is what the layout (`pdf_expunge.content`) says
the page draws; a "character" is what a reader (pdfminer, PDFium) reports.
A "rendering" is PDFium's drawing of a page as pixels, made to compare; a
"picture" is a page that was replaced by an image.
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

RENDERING_SCALE = 1.0      # (b): PDFium draws the page at 72 to the inch
RENDERING_MARGIN = 3       # (b): pixels left out around each box and each removed glyph
RENDERING_GREY = 24        # (b): a pixel changed by this much or less is the same
# (b): pixels that may differ away from the boxes. Not a share of the page: one
# word dropped is a few hundred pixels of a letter page at 72 to the inch.
RENDERING_PIXELS = 0
# (b): of the pixels of the glyphs kept in a text operator that lost one,
# the share that may differ, and the fewest always allowed. Redrawn, such a
# glyph changes at an edge; removed, it changes in all its ink.
REDRAWN_SHARE = 0.10
REDRAWN_PIXELS = 2
PLUMBER_PLACE_TOL = 2.0    # (d), points: pdfminer does not add the character spacing after an
#                            operator's last glyph, so it sees the rest of a line move by it
#                            when an operator is removed whole
ORIGIN_TOL = 0.25          # (d), points: PDFium keeps widths as whole thousandths
# (d), points: where a glyph of a CID font was removed, PDFium may read it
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
                words: dict[int, Iterable[str]] | None = None, *, share: float = UNDER,
                image_boxes: dict[int, list[Box]] | None = None,
                image_places: dict[int, list[Box]] | None = None,
                contents: dict | None = None) -> dict[int, list[str]]:
    """Every page in `boxes` (0-based, PDF user space), judged by the four
    checks: the page's reasons for failing, an empty list when it passes.
    `before` is the file `remove` was given, `after` the file as saved.
    `words` holds, per page, the words (a) looks for; a page with none skips
    (a). `share` is what was given to `remove`. `image_boxes`: per page, the
    boxes under which only the images were removed, and `image_places`,
    where those images were. `contents`: per page, its content in `before`
    as the caller read it already (`content.layout` with `before`'s fonts);
    the rest are read here."""
    image_boxes, image_places = image_boxes or {}, image_places or {}
    boxes = {page_index: list(boxes.get(page_index, ())) for page_index in sorted(set(boxes) | set(image_boxes))}
    page_indexes = sorted(boxes)
    # what check (b) leaves out of its comparison besides the boxes
    ignored = {page_index: list(image_boxes.get(page_index, ())) + list(image_places.get(page_index, ()))
               for page_index in page_indexes}
    # where check (c) looks for images: under both kinds of box
    boxes_for_images = {page_index: boxes[page_index] + list(image_boxes.get(page_index, ()))
                        for page_index in page_indexes}
    out: dict[int, list[str]] = {page_index: [] for page_index in page_indexes}

    # The five readings every check needs. Each is tried by itself, so that a
    # reader that cannot run is named in the reasons of every page.
    readers = {}
    for name, read in (
            ("layout", lambda: _expected(before, page_indexes, boxes, share, contents or {})),
            ("pdfminer before", lambda: pdfminer_chars(before, page_indexes)),
            ("pdfminer after", lambda: pdfminer_chars(after, page_indexes)),
            ("PDFium before", lambda: _pdfium(before, page_indexes, boxes, render=True)),
            ("PDFium after", lambda: _pdfium(after, page_indexes, boxes, render=True, judge=True,
                                             boxes_for_images=boxes_for_images))):
        try:
            readers[name] = read()
        except Exception as error:      # a reader that cannot run fails every page it was to read
            for page_index in page_indexes:
                out[page_index].append(f"{name} could not read the file ({type(error).__name__})")

    # (a) needs none of the five
    if words:
        try:
            words_to_find = {page_index: page_words for page_index, page_words in words.items() if page_index in out}
            for page_index, count in _read_back(after, words_to_find).items():
                if count:
                    out[page_index].append(f"(a) {count} removed value(s) still in the page's text")
        except Exception as error:
            for page_index in words:
                if page_index in out:
                    out[page_index].append(f"(a) could not run ({type(error).__name__})")
    if len(readers) < 5:
        return out

    # (b), (c) and (d), page by page
    expected = readers["layout"]
    miner_before, miner_after = readers["pdfminer before"], readers["pdfminer after"]
    pdfium_before, pdfium_after = readers["PDFium before"], readers["PDFium after"]
    for page_index in page_indexes:
        expected_here = {**expected[page_index], "ignored": ignored[page_index]}
        for check in (_rendering, _under, _outside):
            try:
                out[page_index] += check(page_index, boxes[page_index], expected_here,
                                         miner_before[page_index], miner_after[page_index],
                                         pdfium_before[page_index], pdfium_after[page_index])
            except Exception as error:
                out[page_index].append(f"{check.__doc__.split(':')[0]} could not run ({type(error).__name__})")
    return out


# ---- the checks ---------------------------------------------------------------------------------
#
# Each takes the same arguments, by position: the page, its boxes, what the
# layout expects of the page (`_expected`), then what pdfminer and PDFium
# read before the redaction and after it. Each returns the page's reasons
# for failing that check.

def _rendering(page_index, boxes, expected, miner_before, miner_after, pdfium_before, pdfium_after) -> list[str]:
    """(b): the page's rendering away from the boxes"""
    if pdfium_before["rendering"].shape != pdfium_after["rendering"].shape:
        return ["(b) the page is drawn at another size"]
    before, after, top_left = pdfium_before["rendering"], pdfium_after["rendering"], pdfium_before["top_left"]
    left_out = boxes + expected["ignored"] + expected["removed_cells"]
    redrawn = [cell for kept_cells in expected["redrawn"] for cell in kept_cells]
    differs = _differs(before, after)
    changed = changed_pixels(before, after, left_out + redrawn, top_left, differs=differs)
    out = [f"(b) {changed} pixel(s) changed away from the boxes"] if changed > RENDERING_PIXELS else []
    # the glyphs left out above: an operator's are judged together, a pixel of the rendering being a tenth of a glyph
    differs = differs & ~_box_mask(before.shape, left_out, top_left, RENDERING_MARGIN)
    lost = 0
    for kept_cells in expected["redrawn"]:
        cell_mask = _box_mask(before.shape, kept_cells, top_left, 1)
        lost += int((differs & cell_mask).sum()) > max(REDRAWN_PIXELS, REDRAWN_SHARE * int(cell_mask.sum()))
    if lost:
        out.append(f"(b) {lost} text operator(s) that lost a glyph no longer draw the rest as before")
    return out


def _under(page_index, boxes, expected, miner_before, miner_after, pdfium_before, pdfium_after) -> list[str]:
    """(c): what PDFium finds under a box"""
    out = []
    # a character at a Type3 glyph of the page, and at no other font's: by its
    # origin, which must not be one a removed Type3 glyph was drawn at
    glyphs, removed_flags = expected["glyphs"], expected["removed"]
    type3_flags = [isinstance(getattr(glyph, "font", None), PDFType3Font) for glyph in glyphs]
    count = 0
    if any(type3_flags):
        of_type3 = _near([glyph.origin for glyph, is_type3 in zip(glyphs, type3_flags) if is_type3])
        of_others = _near([glyph.origin for glyph, is_type3 in zip(glyphs, type3_flags) if not is_type3])
        removed_type3 = _near([glyph.origin for glyph, is_type3, removed in zip(glyphs, type3_flags, removed_flags)
                               if is_type3 and removed])
        for origin, middle in pdfium_after["chars"]:
            if origin is not None and of_type3(*origin) and not of_others(*origin):
                count += removed_type3(*origin)
            elif middle is not None:
                count += _inside(middle, boxes)
    else:
        count = sum(_inside(point, boxes) for point in pdfium_after["middles"])
    if count:
        out.append(f"(c) PDFium reads {count} character(s) under a box")
    out += [f"(c) {reason}" for reason in pdfium_after["images"]]
    if pdfium_after["annotations"]:
        out.append(f"(c) {pdfium_after['annotations']} annotation(s) touch a box")
    return out


def _outside(page_index, boxes, expected, miner_before, miner_after, pdfium_before, pdfium_after) -> list[str]:
    """(d): the text outside the boxes"""
    glyphs, removed_flags = expected["glyphs"], expected["removed"]
    if len(miner_before) != len(glyphs) or any(cid != glyph.cid for (_, cid), glyph in zip(miner_before, glyphs)):
        return ["(d) could not run (pdfminer and the layout disagree on the page before)"]

    # pdfminer: the characters kept are the ones read afterwards, in order and in place
    kept = [char for char, removed in zip(miner_before, removed_flags) if not removed]
    if [cid for _, cid in kept] != [cid for _, cid in miner_after]:
        lost = len(kept) - len(miner_after)
        return [f"(d) pdfminer reads other characters outside the boxes ({len(kept)} expected, {len(miner_after)} read"
                + (f", {lost} missing)" if lost > 0 else ")")]
    out = []
    moved = sum(max(abs(a - b) for a, b in zip(was, now)) > PLUMBER_PLACE_TOL
                for (was, _), (now, _) in zip(kept, miner_after))
    if moved:
        out.append(f"(d) pdfminer reads {moved} character(s) more than {PLUMBER_PLACE_TOL:g} pt from where they were")

    # PDFium: nothing is read afterwards where nothing was before
    kept_origins = [glyph.origin for glyph, removed in zip(glyphs, removed_flags) if not removed]
    was_there = _near(pdfium_before["origins"] + kept_origins)
    strays = sum(not was_there(x, y) for x, y in pdfium_after["origins"])
    if strays:
        out.append(f"(d) PDFium reads {strays} character(s) where none was before")

    # PDFium: everything read before is still read, unless a removed glyph was drawn there
    removed_glyphs = [glyph for glyph, removed in zip(glyphs, removed_flags) if removed]
    still_there = _near(pdfium_after["origins"] + [glyph.origin for glyph in removed_glyphs])
    removed_cid = _along([glyph for glyph in removed_glyphs if isinstance(getattr(glyph, "font", None), PDFCIDFont)])
    # a Type3 glyph that paints nothing is a space PDFium cannot know for one
    blank = _near([glyph.origin for glyph in glyphs if getattr(glyph, "blank", False)])
    drawn = _near([glyph.origin for glyph in glyphs if not getattr(glyph, "blank", False)])
    lost = sum(not (still_there(x, y) or removed_cid(x, y) or (blank(x, y) and not drawn(x, y)))
               for x, y in pdfium_before["inked"])
    if lost:
        out.append(f"(d) PDFium no longer reads {lost} character(s) outside the boxes")
    return out


def _read_back(after: bytes, words: dict[int, Iterable[str]]) -> dict[int, int]:
    """(a): per page, how many of the words are found in its text, ignoring case."""
    out = {}
    with pdfplumber.open(io.BytesIO(after)) as doc:
        for page_index, page_words in words.items():
            text = (doc.pages[page_index].extract_text() or "").lower() if page_index < len(doc.pages) else ""
            out[page_index] = sum(1 for word in set(page_words) if word and word.lower() in text)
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
        for page_index, boxes_on_page in boxes.items():
            text_page = doc[page_index].get_textpage()
            text = []
            for char_index in range(raw.FPDFText_CountChars(text_page.raw)):
                spots = []
                if raw.FPDFText_GetCharBox(text_page.raw, char_index, *map(ctypes.byref, sides)):
                    left, right, bottom, top = (side.value for side in sides)
                    spots.append(((left + right) / 2, (bottom + top) / 2))
                # the box PDFium gives a Type3 character can be far from it
                if raw.FPDFText_GetCharOrigin(text_page.raw, char_index, ctypes.byref(x), ctypes.byref(y)):
                    spots.append((x.value, y.value))
                if not any(_inside(spot, boxes_on_page) for spot in spots):
                    text.append(chr(raw.FPDFText_GetUnicode(text_page.raw, char_index)))
            out[page_index] = ["".join(text)]
    for page_index, boxes_on_page in boxes.items():
        try:
            chars = pdfminer_chars(data, [page_index], text=True)[page_index]
        except Exception:       # often why the page became a picture; PDFium, which drew it, has read it
            continue
        # one of no width stands where pdfminer could not place it: a font without
        # widths would have every letter at the first one, in no box
        out[page_index].append("".join(
            char_text for (x0, y0, x1, y1), char_text in chars
            if x1 > x0 and y1 > y0 and not _inside(((x0 + x1) / 2, (y0 + y1) / 2), boxes_on_page)))
    return out


# ---- readers -------------------------------------------------------------------------------------

def _expected(data: bytes, page_indexes: list[int], boxes: dict[int, list[Box]], share: float,
              contents: dict | None = None) -> dict[int, dict]:
    """Per page, what the layout of the file before says the redaction will
    do: every glyph in drawing order (`glyphs`, the order pdfminer reads them
    in), whether each is removed (`removed`), the cells of the removed glyphs
    (`removed_cells`), and, per text operator that loses a glyph, the cells
    of the glyphs kept in it (`redrawn`). PDFium draws those a little
    differently once the operator is rewritten, before the removed glyph as
    well as after it, though it reads every one at the same place (measured,
    not traced in PDFium's code): (b) judges them apart, by how much of them
    changed, and (d) holds them to their place. `contents`: per page, its
    content when the caller has read it already."""
    contents = contents or {}
    pdf = fonts = None
    try:
        out = {}
        for page_index in page_indexes:
            content = contents.get(page_index)
            if content is None:
                if pdf is None:
                    pdf, fonts = pikepdf.open(io.BytesIO(data)), Fonts(data)
                content = layout(pdf.pages[page_index], fonts)
            glyphs = list(content.all_glyphs())
            removed_flags = [under(glyph, boxes[page_index], share) for glyph in glyphs]
            out[page_index] = {
                "glyphs": glyphs,
                "removed": removed_flags,
                "removed_cells": [glyph.bbox for glyph, removed in zip(glyphs, removed_flags) if removed],
                "redrawn": _redrawn(content, boxes[page_index], share,
                                    {id(glyph): removed for glyph, removed in zip(glyphs, removed_flags)}),
            }
        return out
    finally:
        if pdf is not None:
            pdf.close()


def _redrawn(content, boxes: list[Box], share: float, known: dict[int, bool] | None = None) -> list[list[Box]]:
    """Per text operator that loses a glyph, here and in every form drawn, the
    cells of the glyphs kept in it. `known`: whether each glyph is removed,
    by `id`, when the caller worked it out already."""
    known = known or {}
    removed_flags = [known[id(glyph)] if id(glyph) in known else under(glyph, boxes, share)
                     for glyph in content.glyphs]
    rewritten = {glyph.instruction_index for glyph, removed in zip(content.glyphs, removed_flags) if removed}
    kept_cells: dict[int, list[Box]] = {}
    for glyph, removed in zip(content.glyphs, removed_flags):
        if glyph.instruction_index in rewritten and not removed:
            kept_cells.setdefault(glyph.instruction_index, []).append(glyph.bbox)
    out = list(kept_cells.values())
    for use in content.forms:
        out += _redrawn(use.content, boxes, share, known)
    return out


def pdfminer_chars(data: bytes, page_indexes: list[int], *, text: bool = False) -> dict[int, list[tuple]]:
    """Per page: (bbox, cid), or with `text` (bbox, what it reads as), of
    every character pdfminer draws, in drawing order, in PDF user space
    (/Rotate left aside)."""
    class Device(PDFPageAggregator):
        def begin_page(self, page, ctm):
            self.chars = []
            super().begin_page(page, ctm)

        def render_char(self, matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate):
            advance = super().render_char(matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate)
            char = self.cur_item._objs[-1]
            self.chars.append((char.bbox, char.get_text() if text else cid))
            return advance

    resource_manager = PDFResourceManager(caching=True)
    device = Device(resource_manager, laparams=None)
    interpreter = PDFPageInterpreter(resource_manager, device)
    out = {}
    pages = PDFPage.get_pages(io.BytesIO(data), pagenos=set(page_indexes))
    for page_index, page in zip(sorted(page_indexes), pages):
        x0, y0 = float(page.mediabox[0]), float(page.mediabox[1])
        page.rotate = 0
        interpreter.process_page(page)
        out[page_index] = [((bbox[0] + x0, bbox[1] + y0, bbox[2] + x0, bbox[3] + y0), cid)
                           for bbox, cid in device.chars]
    if len(out) != len(page_indexes):
        raise ValueError("pdfminer did not read every page")
    return out


def _pdfium(data: bytes, page_indexes: list[int], boxes: dict[int, list[Box]], *, render: bool = False,
            judge: bool = False, boxes_for_images: dict[int, list[Box]] | None = None) -> dict[int, dict]:
    """Per page, as PDFium reads it: the origin and the middle of every
    character it reads from the content (`origins`, `middles`; `inked`: the
    origins of those that are not spaces; `chars`: each one's origin and
    middle together). With `render`, also the page drawn grey, not turned
    (`rendering`), and where its top left corner is in user space
    (`top_left`). With `judge`, also what is left under the boxes in
    annotations, and in images under `boxes_for_images` (the boxes when not
    given)."""
    doc = pdfium.PdfDocument(data)
    x, y = ctypes.c_double(), ctypes.c_double()
    left, right, bottom, top = (ctypes.c_double() for _ in range(4))
    out = {}
    # PDFium answers US Letter for a page whose size is set in the page tree
    pdf = pikepdf.open(io.BytesIO(data)) if render else None
    try:
        for page_index in page_indexes:
            page = doc[page_index]
            text_page = page.get_textpage()
            origins, middles, inked, chars = [], [], [], []
            for char_index in range(raw.FPDFText_CountChars(text_page.raw)):
                if raw.FPDFText_IsGenerated(text_page.raw, char_index) == 1:
                    continue
                origin = middle = None
                if raw.FPDFText_GetCharOrigin(text_page.raw, char_index, ctypes.byref(x), ctypes.byref(y)):
                    origin = (x.value, y.value)
                    origins.append((x.value, y.value))
                    # PDFium drops a space that comes to stand beside another once a word between them is gone
                    if not chr(raw.FPDFText_GetUnicode(text_page.raw, char_index)).isspace():
                        inked.append(origins[-1])
                if raw.FPDFText_GetCharBox(text_page.raw, char_index, ctypes.byref(left), ctypes.byref(right),
                                           ctypes.byref(bottom), ctypes.byref(top)):
                    middle = ((left.value + right.value) / 2, (bottom.value + top.value) / 2)
                    middles.append(middle)
                chars.append((origin, middle))
            text_page.close()
            read = {"origins": origins, "middles": middles, "inked": inked, "chars": chars}
            if render:
                pixels = page.render(scale=RENDERING_SCALE, rotation=(360 - page.get_rotation()) % 360,
                                     grayscale=True, draw_annots=False).to_numpy()
                read["rendering"] = (pixels[..., 0] if pixels.ndim == 3 else pixels).copy()
                box = visible_box(pdf.pages[page_index])
                read["top_left"] = (box[0], box[3])
            if judge:
                read["images"] = _images_under(page, (boxes_for_images or boxes)[page_index])
                read["annotations"] = _annotations_touching(page, boxes[page_index])
            out[page_index] = read
            page.close()
    finally:
        doc.close()
        if pdf is not None:
            pdf.close()
    return out


def _images_under(page, boxes: list[Box]) -> list[str]:
    """What is wrong with the images under the boxes: an image drawn there
    whose samples wholly under a box are not one colour (or, when only one
    is, not white), or one under a box that cannot be judged (drawn at a
    slant, or that PDFium cannot read)."""
    mixed = slanted = unread = 0
    for image in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE]):
        matrix, parent = image.get_matrix(), image.container
        while parent is not None:
            matrix, parent = matrix.multiply(parent.get_matrix()), parent.container
        a, b, c, d, e, f = matrix.get()
        det = a * d - b * c
        if abs(det) < 1e-12 or not touches((a, b, c, d, e, f), boxes):
            continue
        upright = abs(b) + abs(c) < 1e-9
        if not upright and min(abs(a), abs(b)) > 0.01 * max(abs(a), abs(b)):
            slanted += 1
            continue
        try:
            pixels = np.array(image.get_bitmap(render=False).to_numpy())
        except Exception:
            unread += 1
            continue
        h, w = pixels.shape[:2]
        for x0, y0, x1, y1 in boxes:
            corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
            us = sorted((d * (cx - e) - c * (cy - f)) / det for cx, cy in corners)
            vs = sorted((a * (cy - f) - b * (cx - e)) / det for cx, cy in corners)
            # the samples wholly inside the box's own shape in the image, which a small slant makes a little smaller
            (u0, u1), (v0, v1), pad = (us[1], us[2]), (vs[1], vs[2]), 0 if upright else 2
            gx0, gx1 = max(0, int(np.ceil(u0 * w)) + pad), min(w, int(np.floor(u1 * w)) - pad)
            gy0, gy1 = max(0, int(np.ceil((1 - v1) * h)) + pad), min(h, int(np.floor((1 - v0) * h)) - pad)
            if gx1 > gx0 and gy1 > gy0:
                part = pixels[gy0:gy1, gx0:gx1].reshape(-1, pixels.shape[2] if pixels.ndim == 3 else 1)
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
    count = 0
    rect = raw.FS_RECTF()
    for index in range(raw.FPDFPage_GetAnnotCount(page.raw)):
        annot = raw.FPDFPage_GetAnnot(page.raw, index)
        if not annot:
            continue
        try:
            if raw.FPDFAnnot_GetRect(annot, ctypes.byref(rect)):
                ax0, ax1 = sorted((rect.left, rect.right))
                ay0, ay1 = sorted((rect.bottom, rect.top))
                count += any(ax0 < box[2] and box[0] < ax1 and ay0 < box[3] and box[1] < ay1 for box in boxes)
        finally:
            raw.FPDFPage_CloseAnnot(annot)
    return count


def changed_pixels(before: np.ndarray, after: np.ndarray, boxes: list[Box], top_left: tuple[float, float], *,
                   differs: np.ndarray | None = None) -> int:
    """How many pixels of the rendering away from `boxes` (RENDERING_MARGIN
    clear of them) are not the same before and after. `top_left`: where the
    rendering's top left corner is in user space.

    Why a pixel may differ and not count: a pixel counts only when no pixel
    next to its place in the other rendering is like it. PDFium sets each
    glyph of a text operator on whole pixels counted from the operator's
    first glyph, so when that glyph is removed the rest can be drawn a pixel
    over, though it reads them at the same place to a hundredth of a point.

    `differs`: `_differs(before, after)`, when the caller has it already."""
    if differs is None:
        differs = _differs(before, after)
    return int((differs & ~_box_mask(before.shape, boxes, top_left, RENDERING_MARGIN)).sum())


def _differs(before: np.ndarray, after: np.ndarray) -> np.ndarray:
    """Pixels of `before` unlike every pixel of `after` at their place or
    next to it (by more than RENDERING_GREY): the nine places compared one
    shift at a time."""
    around = np.pad(after, 1, mode="edge").astype(np.int16)
    was = before.astype(np.int16)
    h, w = was.shape
    least = None
    for dy in range(3):
        for dx in range(3):
            difference = np.abs(around[dy:dy + h, dx:dx + w] - was)
            least = difference if least is None else np.minimum(least, difference, out=least)
    return least > RENDERING_GREY


def _box_mask(shape: tuple[int, int], boxes: list[Box], top_left: tuple[float, float], margin: int) -> np.ndarray:
    """The pixels of the rendering `boxes` touch, with `margin` more around each."""
    left, top = top_left
    scale = RENDERING_SCALE
    out = np.zeros(shape, dtype=bool)
    for x0, y0, x1, y1 in boxes:
        out[max(0, int((top - y1) * scale) - margin):max(0, int((top - y0) * scale) + margin + 1),
            max(0, int((x0 - left) * scale) - margin):max(0, int((x1 - left) * scale) + margin + 1)] = True
    return out


def _inside(point, boxes: list[Box]) -> bool:
    """Is the point inside one of the boxes, edges included?"""
    return any(box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3] for box in boxes)


def _along(glyphs):
    """A lookup: was one of `glyphs` drawn within CID_ALONG_TOL of (x, y)
    along its own line and ORIGIN_TOL across it?"""
    grid: dict[tuple[int, int], list] = {}
    for glyph in glyphs:
        grid.setdefault((int(glyph.origin[0] // 1.0), int(glyph.origin[1] // 1.0)), []).append(glyph)

    def has(x: float, y: float) -> bool:
        cx, cy = int(x // 1.0), int(y // 1.0)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for glyph in grid.get((cx + dx, cy + dy), ()):
                    # the glyph's own up, from its cell; along the line is a quarter turn clockwise
                    ux, uy = glyph.quad[3][0] - glyph.quad[0][0], glyph.quad[3][1] - glyph.quad[0][1]
                    length = (ux * ux + uy * uy) ** 0.5
                    if not length:
                        continue
                    ux, uy = ux / length, uy / length
                    ex, ey = x - glyph.origin[0], y - glyph.origin[1]
                    if abs(ex * uy - ey * ux) <= CID_ALONG_TOL and abs(ex * ux + ey * uy) <= ORIGIN_TOL:
                        return True
        return False
    return has


def _near(points: list[tuple[float, float]]):
    """A lookup: is any of `points` within ORIGIN_TOL of (x, y)?"""
    grid_size = 0.25
    grid: dict[tuple[int, int], list] = {}
    for point in points:
        grid.setdefault((int(point[0] // grid_size), int(point[1] // grid_size)), []).append(point)

    def has(x: float, y: float) -> bool:
        cx, cy = int(x // grid_size), int(y // grid_size)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for px, py in grid.get((cx + dx, cy + dy), ()):
                    if abs(px - x) <= ORIGIN_TOL and abs(py - y) <= ORIGIN_TOL:
                        return True
        return False
    return has
