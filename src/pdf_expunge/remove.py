# Adapted from EmbedPDF's CloudPDF Runtime Additions, core/fpdfapi/edit/cpdf_text_redactor.cpp
# and cpdf_image_redactor.cpp
# Copyright 2025-2026 CloudPDF LTD, SPDX-License-Identifier: Apache-2.0
# Changed: rewritten in Python on pikepdf, pdfminer.six and PDFium.
# The rules about when to change a page follow JPDFium's (MIT, Copyright (c) 2026
# Stirling Tools). See NOTICE and THIRD_PARTY_LICENSES.
"""Take what is under boxes out of a PDF page's drawing instructions.

`pdf_expunge.content.layout` says where everything lands. Here:

  text      the character codes under a box are removed from their text
            operator and a spacing number is written where they were, so
            every code that is kept is drawn where it was;
  images    the samples under a box are blanked in a new image drawn in
            place of the old (`pdf_expunge.images`); an image the boxes
            cover, or that cannot be read, is removed whole, and so is an
            inline image a box touches. `images=WHOLE` removes every
            image a box touches;
  drawings  a path that one box covers whole is removed. A path a
            box only partly covers is kept, for the cover drawn over the box
            to hide, and a path that sets the clip is never touched:
            removing part of a clip can uncover what it was hiding.

Nothing else in the stream is rewritten. The method is EmbedPDF's; the rules
are JPDFium's:

  - a page is changed whole or not at all. If anything under a box cannot
    be removed with certainty, `Removal.cannot` says why, the page is left
    as it was, and the caller flattens it (makes it a picture);
  - a form (a letterhead, a merged page) that loses text is written as a
    new object for this one place, so the same form drawn elsewhere, on
    this page or another, keeps its text;
  - a copy of the removed text kept beside it (/ActualText, /Alt, /E on
    marked content, around the text or around the form that draws it) is removed
    with it.

Nothing is drawn here: the cover over each box is the caller's.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

import pikepdf
from pikepdf import Array, ContentStreamInstruction, Dictionary, Name, Operator

from .content import TEXT_COPIES, Content, Fonts, Glyph, Use, layout, page_resources
from .images import erase, touches

Box = tuple[float, float, float, float]      # x0, y0, x1, y1 in PDF user space
# A glyph is removed once this share of its cell is under a box:
# a box drawn a little tight still takes the letters at its edges.
UNDER = 0.10
NOT_COPIED = ("/Length", "/Filter", "/DecodeParms")
# what to do with an image a box touches
PIXELS, WHOLE, KEEP = "pixels", "whole", "keep"
# reasons from the layout that only matter when text is to be removed
OF_TEXT = ("font not readable", "Type3 font", "vertical writing", "CMap with codes of several lengths",
           "font size zero", "no font set")
INSIDE_TOL = 0.01        # points: a drawing this far outside a box's edge still counts as inside it


@dataclass
class Removal:
    """What `remove` did to one page."""
    glyphs: int = 0                                   # character codes removed
    forms: int = 0                                    # forms written anew for this page
    images: int = 0                                   # images drawn anew with a hole
    images_out: int = 0                               # images removed whole
    drawings: int = 0                                 # paths removed
    cannot: list[str] = field(default_factory=list)   # why not; the page is then unchanged
    unread: list[str] = field(default_factory=list)   # why an image was removed whole that the boxes did not cover
    images_were: list[Box] = field(default_factory=list)   # where on the page the images removed whole were drawn
    # The forms and images this page drew and no longer does. A page that was
    # changed lists only what it still draws; another page may list them.
    replaced: list[pikepdf.Object] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        """Whether the page was rewritten."""
        return bool(self.glyphs or self.images or self.images_out or self.drawings) and not self.cannot


def _area(quad) -> float:
    """The area of a four-cornered cell (shoelace formula)."""
    return abs(sum(quad[i][0] * quad[(i + 1) % 4][1] - quad[(i + 1) % 4][0] * quad[i][1] for i in range(4))) / 2.0


def under(glyph: Glyph, boxes: list[Box], share: float = UNDER) -> bool:
    """Is this glyph under one of the boxes: its centre inside, or `share` of
    its cell inside the box. On text that is not upright the overlap is measured
    on the box around the cell, which errs towards removing."""
    x0, y0, x1, y1 = glyph.bbox
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    area = _area(glyph.quad)
    for bx0, by0, bx1, by1 in boxes:
        if bx0 <= cx <= bx1 and by0 <= cy <= by1:
            return True
        if area > 0:
            w, h = min(x1, bx1) - max(x0, bx0), min(y1, by1) - max(y0, by0)
            if w > 0 and h > 0 and w * h >= share * area:
                return True
    return False


@dataclass
class _Plan:
    """What to change in one content stream; nothing is changed while planning."""
    content: Content
    # Each dictionary and set below is keyed by the index of an instruction in the stream.
    # text instruction -> its glyphs, and which of them are removed (by position in that list)
    shows: dict[int, tuple[list[Glyph], set[int]]] = field(default_factory=dict)
    without_copies: set[int] = field(default_factory=set)      # BDC instructions that lose their text copy
    images: dict[int, pikepdf.Object] = field(default_factory=dict)     # Do -> the image to draw instead
    removed: set[int] = field(default_factory=set)             # instructions that are removed
    children: list[tuple[Use, _Plan]] = field(default_factory=list)     # every form drawn
    glyphs: int = 0                                            # how many glyphs are removed, forms included

    @property
    def changed(self) -> bool:
        """Whether this stream, or a form it draws, has anything to rewrite."""
        return bool(self.shows or self.images or self.removed or any(child.changed for _, child in self.children))


def _plan(content: Content, boxes: list[Box], share: float, cannot: list[str], text: bool) -> _Plan:
    """The text to go, here and in every form drawn."""
    plan = _Plan(content)

    def untag(index: int) -> None:
        """The text copies on the marked content around instruction `index` go."""
        for start, end, inline in content.tagged:
            if start < index < end:
                if inline:
                    plan.without_copies.add(start)
                else:
                    cannot.append("a copy of the text in a named property list")

    by_instruction: dict[int, list[tuple[Glyph, bool]]] = defaultdict(list)
    split_runs: set[int] = set()     # doubtful runs (Glyph.run) of which some glyph is kept
    for glyph in content.glyphs if text else ():
        removed = under(glyph, boxes, share)
        by_instruction[glyph.instruction_index].append((glyph, removed))
        if glyph.run and not removed:
            split_runs.add(glyph.run)
    for index, flagged in by_instruction.items():
        glyphs = [glyph for glyph, _ in flagged]
        removed_indexes = {position for position, (_, removed) in enumerate(flagged) if removed}
        if not removed_indexes:
            continue
        # where a doubtful glyph stands matters only when one of its run stays
        if any(glyphs[position].unsure and glyphs[position].run in split_runs for position in removed_indexes):
            cannot.append("text after a code the font gives no width")
        if any(glyphs[position].render >= 4 for position in removed_indexes):
            cannot.append("text used as a clipping shape")
        plan.shows[index] = (glyphs, removed_indexes)
        plan.glyphs += len(removed_indexes)
        untag(index)
    for use in content.forms:
        child = _plan(use.content, boxes, share, cannot, text)
        plan.children.append((use, child))
        plan.glyphs += child.glyphs
        if child.glyphs:
            untag(use.instruction_index)     # a tag here around the form holds a copy of what was removed inside it
    return plan


def _whole_in_a_box(bbox: Box, boxes: list[Box]) -> bool:
    """Is `bbox` wholly inside one of the boxes (to INSIDE_TOL)? Several
    boxes that hide it only together do not count."""
    x0, y0, x1, y1 = bbox
    return any(box[0] - INSIDE_TOL <= x0 and x1 <= box[2] + INSIDE_TOL
               and box[1] - INSIDE_TOL <= y0 and y1 <= box[3] + INSIDE_TOL
               for box in boxes)


def _drawn_at(ctm) -> Box:
    """The box around an image drawn with this matrix: the unit square, placed."""
    a, b, c, d, e, f = ctm
    xs, ys = (e, e + a, e + c, e + a + c), (f, f + b, f + d, f + b + d)
    return (min(xs), min(ys), max(xs), max(ys))


def _plan_rest(pdf: pikepdf.Pdf, plan: _Plan, boxes: list[Box], images: str, drawings: bool,
               removal: Removal) -> None:
    """The images and drawings to go, added to a plan whose text is settled.
    New images are made here as objects nothing refers to; a file saved
    without them being drawn does not hold them."""
    content = plan.content
    for use in content.images if images != KEEP else ():
        if use.name is None or images == WHOLE:
            if touches(use.ctm, boxes):
                plan.removed.add(use.instruction_index)
                removal.images_out += 1
                removal.images_were.append(_drawn_at(use.ctm))
                if use.name is not None:
                    removal.replaced.append(use.obj)
            continue
        erased = erase(pdf, use.obj, use.ctm, boxes, content.resources)
        if erased is None:
            continue
        removal.replaced.append(use.obj)
        if erased.whole:
            plan.removed.add(use.instruction_index)
            removal.images_out += 1
            removal.images_were.append(_drawn_at(use.ctm))
            if erased.why:
                removal.unread.append(erased.why)
        else:
            plan.images[use.instruction_index] = erased.new
            removal.images += 1
    for path in content.paths if drawings else ():
        if path.clean and not path.clip and path.paint != "n" and _whole_in_a_box(path.bbox, boxes):
            plan.removed.update(range(path.start, path.end + 1))
            removal.drawings += 1
    for _use, child in plan.children:
        _plan_rest(pdf, child, boxes, images, drawings, removal)


def _number(value: float):
    """A distance as a TJ array holds it: a whole number where it is one."""
    value = round(value, 4)          # of a thousandth of the font size: far below anything drawn
    return int(value) if value == int(value) else Decimal(f"{value:.4f}")


def _reshow(instruction, glyphs: list[Glyph], removed_indexes: set[int]) -> list:
    """The instructions that draw what is left of one text operator: the codes
    that are kept, and in place of each run that was removed, the distance it covered.

    When the operator's first glyph is removed, what comes before the first glyph
    that is kept is written as a TJ of its own. To the PDF specification the
    two TJs are the one; pdfminer, which the check reads with, adds the
    character spacing once more after a number that opens an array, and
    would see every later glyph of the line move by it."""
    operator = str(instruction.operator)
    operands = instruction.operands
    items = list(operands[0]) if operator == "TJ" else [operands[2] if operator == '"' else operands[0]]
    by_item: dict[int, list[tuple[Glyph, bool]]] = defaultdict(list)
    for glyph_position, glyph in enumerate(glyphs):
        by_item[glyph.item].append((glyph, glyph_position in removed_indexes))
    new_items: list = []
    kept = bytearray()       # the codes that stay, until the next gap closes the string
    gap = 0.0                # the distance the removed codes covered, as one TJ number

    def close_string() -> None:
        if kept:
            new_items.append(pikepdf.String(bytes(kept)))
            kept.clear()

    def close_gap() -> None:
        nonlocal gap
        if gap:
            close_string()
            new_items.append(_number(gap))
            gap = 0.0

    for item_index, item in enumerate(items):
        if not isinstance(item, pikepdf.String):
            close_gap()
            close_string()
            new_items.append(item)
            continue
        data, position = bytes(item), 0
        for glyph, removed in sorted(by_item.get(item_index, ()), key=lambda pair: pair[0].start):
            if glyph.start > position:             # bytes that are no code of this font: left as they are
                close_gap()
                kept.extend(data[position:glyph.start])
            if removed:
                gap -= glyph.advance
            else:
                close_gap()
                kept.extend(data[glyph.start:glyph.end])
            position = glyph.end
        if position < len(data):
            close_gap()
            kept.extend(data[position:])
        close_string()
    close_gap()

    out = []
    if operator == '"':
        out += [ContentStreamInstruction([operands[0]], Operator("Tw")),
                ContentStreamInstruction([operands[1]], Operator("Tc"))]
    if operator in ("'", '"'):
        out.append(ContentStreamInstruction([], Operator("T*")))
    # glyphs are in drawing order: the first is the operator's first glyph
    opened_by_glyph = all(isinstance(item, pikepdf.String) for item in items[:glyphs[0].item])
    first_kept = next((n for n, element in enumerate(new_items) if isinstance(element, pikepdf.String)), None)
    if opened_by_glyph and 0 in removed_indexes and first_kept:
        out.append(ContentStreamInstruction([Array(new_items[:first_kept])], Operator("TJ")))
        new_items = new_items[first_kept:]
    out.append(ContentStreamInstruction([Array(new_items)], Operator("TJ")))
    return out


def _without_copies(instruction):
    """A BDC instruction again, its property list without the text copies."""
    tag, props = instruction.operands[0], instruction.operands[1]
    kept = Dictionary()
    for key in props.keys():
        if key not in TEXT_COPIES:
            kept[key] = props[key]
    return ContentStreamInstruction([tag, kept], Operator("BDC"))


def _own_resources(resources, added: dict[str, pikepdf.Object], needed: set[str]) -> Dictionary:
    """A copy of `resources` whose /XObject holds `added` and, of what it
    held, only `needed`: the forms and images still drawn through it. One
    that is listed and not drawn would stay in the file, text and all: the
    form this content stopped drawing, and also the form inside it that a
    careless producer listed here as well. The original, which other pages
    and forms may share, is not touched."""
    new, xobjects = Dictionary(), Dictionary()
    if resources is not None:
        for key in resources.keys():
            new[key] = resources[key]
        old = resources.get("/XObject")
        for key in (old.keys() if old is not None else ()):
            if key in needed:
                xobjects[key] = old[key]
    for name, obj in added.items():
        xobjects[name] = obj
    new["/XObject"] = xobjects
    return new


def _fresh_name(resources, taken: set[str]) -> str:
    """An /XObject name that neither `resources` nor `taken` holds yet; added to `taken`."""
    old = resources.get("/XObject") if resources is not None else None
    used = set(old.keys()) if old is not None else set()
    n = 1
    while f"/ExpungeR{n}" in used or f"/ExpungeR{n}" in taken:
        n += 1
    taken.add(f"/ExpungeR{n}")
    return f"/ExpungeR{n}"


def _names_drawn(instructions) -> set[str]:
    """The /XObject names these instructions draw (Do)."""
    return {str(instruction.operands[0]) for instruction in instructions if str(instruction.operator) == "Do"}


def _borrows(content: Content) -> set[str]:
    """The names an unchanged content draws by, with those of the forms in it
    that have no /Resources of their own and so look theirs up in its."""
    out = _names_drawn(content.instructions)
    for use in content.forms:
        if use.obj.get("/Resources") is None:
            out |= _borrows(use.content)
    return out


def _build(pdf: pikepdf.Pdf, plan: _Plan,
           removal: Removal) -> tuple[bytes, dict[str, pikepdf.Object], set[str]]:
    """The new stream for this plan's content, the new forms and images it
    draws under the names it now draws them by, and every name its
    resources must still hold. Makes objects; changes none."""
    content = plan.content
    renamed: dict[int, str] = {}
    added: dict[str, pikepdf.Object] = {}
    taken: set[str] = set()
    needed: set[str] = set()
    for use, child in plan.children:
        has_own_resources = use.obj.get("/Resources") is not None
        if not child.changed:
            if not has_own_resources:
                needed |= _borrows(child.content)
            continue
        data, inner, wanted = _build(pdf, child, removal)
        form = pdf.make_stream(data)
        for key in use.obj.keys():
            if key not in NOT_COPIED:
                form[key] = use.obj[key]
        if has_own_resources or inner:
            form["/Resources"] = _own_resources(child.content.resources, inner, wanted)
        else:
            needed |= wanted
        name = _fresh_name(content.resources, taken)
        renamed[use.instruction_index], added[name] = name, form
        removal.forms += 1
        removal.replaced.append(use.obj)
    for index, image in plan.images.items():
        name = _fresh_name(content.resources, taken)
        renamed[index], added[name] = name, image
    out = []
    for index, instruction in enumerate(content.instructions):
        if index in plan.removed:
            continue
        if index in plan.shows:
            out.extend(_reshow(instruction, *plan.shows[index]))
        elif index in renamed:
            out.append(ContentStreamInstruction([Name(renamed[index])], Operator("Do")))
        elif index in plan.without_copies:
            out.append(_without_copies(instruction))
        else:
            out.append(instruction)
    return pikepdf.unparse_content_stream(out), added, needed | _names_drawn(out)


def remove(pdf: pikepdf.Pdf, page: pikepdf.Page, boxes: list[Box], fonts: Fonts, *, text: bool = True,
           images: str = PIXELS, drawings: bool = True, share: float = UNDER,
           content: Content | None = None) -> Removal:
    """Take what is under `boxes` (PDF user space) out of `page`, in its own
    content and in the forms it draws: the characters, the image samples
    (`images`: PIXELS, WHOLE for every image a box touches, KEEP for none)
    and the drawings a box covers. The page is changed only when `cannot`
    comes back empty. `fonts` must be of the bytes `pdf` was opened from.
    The caller keeps `pdf` open and saves it whole (never incrementally), so
    the streams replaced here are not in the file it writes. `content`: the
    page's layout (`content.layout` with `fonts`), when the caller has
    it already; planning changes nothing in it."""
    removal = Removal()
    if not boxes:
        return removal
    content = layout(page, fonts) if content is None else content
    removal.cannot += [reason for reason in content.all_unsupported() if text or reason not in OF_TEXT]
    plan = _plan(content, boxes, share, removal.cannot, text)
    removal.cannot = sorted(set(removal.cannot))
    removal.glyphs = plan.glyphs
    if removal.cannot:
        return removal
    _plan_rest(pdf, plan, boxes, images, drawings, removal)
    if not plan.changed:
        return removal
    data, added, needed = _build(pdf, plan, removal)
    stream = pdf.make_stream(data)
    page.obj["/Resources"] = _own_resources(page_resources(page), added, needed)
    page.obj["/Contents"] = stream
    return removal


def remove_text(pdf: pikepdf.Pdf, page: pikepdf.Page, boxes: list[Box], fonts: Fonts, *,
                share: float = UNDER) -> Removal:
    """`remove`, the text only."""
    return remove(pdf, page, boxes, fonts, images=KEEP, drawings=False, share=share)
