# Adapted from EmbedPDF's CloudPDF Runtime Additions, core/fpdfapi/edit/cpdf_text_redactor.cpp
# and cpdf_image_redactor.cpp
# Copyright 2025-2026 CloudPDF LTD, SPDX-License-Identifier: Apache-2.0
# Changed: rewritten in Python on pikepdf, pdfminer.six and PDFium.
# The rules about when to change a page follow JPDFium's (MIT, Copyright (c) 2026
# Stirling Tools). See NOTICE and THIRD_PARTY_LICENSES.
"""Take what is under boxes out of a PDF page's drawing instructions.

`pdf_expunge.content.layout` says where everything lands. Here:

  text      the character codes under a box are cut out of their text
            operator and a spacing number is written where they were, so
            every code that stays is drawn where it was;
  images    the samples under a box are blanked in a new image drawn in
            place of the old (`pdf_expunge.images`); an image the boxes
            cover, or that cannot be read, is taken out whole, and so is an
            inline image a box touches. `images=WHOLE` takes out every
            image a box touches;
  drawings  a path that one box covers whole is taken out. A path a
            box only partly covers stays, for the cover drawn over the box
            to hide, and a path that sets the clip is never touched:
            removing part of a clip can uncover what it was hiding.

Nothing else in the stream is rewritten. The method is EmbedPDF's; the rules
are JPDFium's:

  - a page is changed whole or not at all. If anything under a box cannot
    be removed with certainty, `Removal.cannot` says why, the page is left
    as it was, and the caller flattens it;
  - a form (a letterhead, a merged page) that loses text is written as a
    new object for this one place, so the same form drawn elsewhere, on
    this page or another, keeps its text;
  - a copy of the removed text kept beside it (/ActualText, /Alt, /E on
    marked content, around the text or around the form that draws it) goes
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
# A glyph goes once this share of its cell is under a box:
# a box drawn a little tight still takes the letters at its edges.
UNDER = 0.10
NOT_COPIED = ("/Length", "/Filter", "/DecodeParms")
# what to do with an image a box touches
PIXELS, WHOLE, KEEP = "pixels", "whole", "keep"
# reasons from the layout that only matter when text is to be removed
OF_TEXT = ("font not readable", "Type3 font", "vertical writing", "CMap with codes of several lengths",
           "font size zero", "no font set")
COVER_TOL = 0.01         # points: a drawing this far outside a box's edge is still covered by it


@dataclass
class Removal:
    """What `remove` did to one page."""
    glyphs: int = 0                                   # character codes taken out
    forms: int = 0                                    # forms written anew for this page
    images: int = 0                                   # images drawn anew with a hole
    images_out: int = 0                               # images taken out whole
    drawings: int = 0                                 # paths taken out
    cannot: list[str] = field(default_factory=list)   # why not; the page is then unchanged
    unread: list[str] = field(default_factory=list)   # why an image went whole that the boxes did not cover
    images_were: list[Box] = field(default_factory=list)   # where on the page the images taken out whole were drawn
    # The forms and images this page drew and no longer does. A page that was
    # changed lists only what it still draws; another page may list them.
    replaced: list[pikepdf.Object] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.glyphs or self.images or self.images_out or self.drawings) and not self.cannot


def _area(quad) -> float:
    return abs(sum(quad[i][0] * quad[(i + 1) % 4][1] - quad[(i + 1) % 4][0] * quad[i][1] for i in range(4))) / 2.0


def under(g: Glyph, boxes: list[Box], share: float = UNDER) -> bool:
    """Is this glyph under one of the boxes: its centre inside, or `share` of
    its cell covered. On text that is not upright the cover is measured on the
    box around the cell, which errs towards removing."""
    x0, y0, x1, y1 = g.bbox
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    area = _area(g.quad)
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
    shows: dict[int, tuple[list[Glyph], set[int]]] = field(default_factory=dict)   # op -> its glyphs, the ones to go
    strip: set[int] = field(default_factory=set)        # BDC instructions that lose their text copy
    images: dict[int, pikepdf.Object] = field(default_factory=dict)                # Do -> the image to draw instead
    cut: set[int] = field(default_factory=set)          # instructions that go
    children: list[tuple[Use, _Plan]] = field(default_factory=list)              # every form drawn
    glyphs: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.shows or self.images or self.cut or any(c.changed for _, c in self.children))


def _plan(content: Content, boxes: list[Box], share: float, cannot: list[str], text: bool) -> _Plan:
    """The text to go, here and in every form drawn."""
    plan = _Plan(content)

    def untag(op: int) -> None:
        """The text copies on the marked content around instruction `op` go."""
        for start, end, inline in content.tagged:
            if start < op < end:
                if inline:
                    plan.strip.add(start)
                else:
                    cannot.append("a copy of the text in a named property list")

    by_op: dict[int, list[tuple[Glyph, bool]]] = defaultdict(list)
    split: set[int] = set()          # doubtful runs (Glyph.run) of which some glyph is to stay
    for g in content.glyphs if text else ():
        hit = under(g, boxes, share)
        by_op[g.instruction_index].append((g, hit))
        if g.run and not hit:
            split.add(g.run)
    for op, found in by_op.items():
        glyphs = [g for g, _ in found]
        hits = {i for i, (_, hit) in enumerate(found) if hit}
        if not hits:
            continue
        # where a doubtful glyph stands matters only when one of its run stays
        if any(glyphs[i].unsure and glyphs[i].run in split for i in hits):
            cannot.append("text after a code the font gives no width")
        if any(glyphs[i].render >= 4 for i in hits):
            cannot.append("text used as a clipping shape")
        plan.shows[op] = (glyphs, hits)
        plan.glyphs += len(hits)
        untag(op)
    for use in content.forms:
        child = _plan(use.content, boxes, share, cannot, text)
        plan.children.append((use, child))
        plan.glyphs += child.glyphs
        if child.glyphs:
            untag(use.instruction_index)            # a tag here around the form holds a copy of what went inside it
    return plan


def _covered(bbox: Box, boxes: list[Box]) -> bool:
    x0, y0, x1, y1 = bbox
    return any(b[0] - COVER_TOL <= x0 and x1 <= b[2] + COVER_TOL and b[1] - COVER_TOL <= y0 and y1 <= b[3] + COVER_TOL
               for b in boxes)


def _drawn_at(ctm) -> Box:
    """The box around an image drawn with this matrix: the unit square, placed."""
    a, b, c, d, e, f = ctm
    xs, ys = (e, e + a, e + c, e + a + c), (f, f + b, f + d, f + b + d)
    return (min(xs), min(ys), max(xs), max(ys))


def _plan_rest(pdf: pikepdf.Pdf, plan: _Plan, boxes: list[Box], images: str, drawings: bool, done: Removal) -> None:
    """The images and drawings to go, added to a plan whose text is settled.
    New images are made here as objects nothing refers to; a file saved
    without them being drawn does not hold them."""
    content = plan.content
    for use in content.images if images != KEEP else ():
        if use.name is None or images == WHOLE:
            if touches(use.ctm, boxes):
                plan.cut.add(use.instruction_index)
                done.images_out += 1
                done.images_were.append(_drawn_at(use.ctm))
                if use.name is not None:
                    done.replaced.append(use.obj)
            continue
        found = erase(pdf, use.obj, use.ctm, boxes, content.resources)
        if found is None:
            continue
        done.replaced.append(use.obj)
        if found.whole:
            plan.cut.add(use.instruction_index)
            done.images_out += 1
            done.images_were.append(_drawn_at(use.ctm))
            if found.why:
                done.unread.append(found.why)
        else:
            plan.images[use.instruction_index] = found.new
            done.images += 1
    for d in content.paths if drawings else ():
        if d.clean and not d.clip and d.paint != "n" and _covered(d.bbox, boxes):
            plan.cut.update(range(d.start, d.end + 1))
            done.drawings += 1
    for _use, child in plan.children:
        _plan_rest(pdf, child, boxes, images, drawings, done)


def _number(v: float):
    v = round(v, 4)          # of a thousandth of the font size: far below anything drawn
    return int(v) if v == int(v) else Decimal(f"{v:.4f}")


def _reshow(ins, glyphs: list[Glyph], hits: set[int]) -> list:
    """The instructions that draw what is left of one text operator: the codes
    that stay, and in place of each run that went, the distance it covered.

    When the operator's first glyph goes, what comes before the first glyph
    that stays is written as a TJ of its own. To the PDF specification the
    two TJs are the one; pdfminer, which the check reads with, adds the
    character spacing once more after a number that opens an array, and
    would see every later glyph of the line move by it."""
    op = str(ins.operator)
    a = ins.operands
    items = list(a[0]) if op == "TJ" else [a[2] if op == '"' else a[0]]
    by_item: dict[int, list[tuple[Glyph, bool]]] = defaultdict(list)
    for i, g in enumerate(glyphs):
        by_item[g.item].append((g, i in hits))
    new: list = []
    kept = bytearray()
    gap = 0.0

    def close_string() -> None:
        if kept:
            new.append(pikepdf.String(bytes(kept)))
            kept.clear()

    def close_gap() -> None:
        nonlocal gap
        if gap:
            close_string()
            new.append(_number(gap))
            gap = 0.0

    for i, it in enumerate(items):
        if not isinstance(it, pikepdf.String):
            close_gap()
            close_string()
            new.append(it)
            continue
        data, at = bytes(it), 0
        for g, hit in sorted(by_item.get(i, ()), key=lambda gh: gh[0].start):
            if g.start > at:             # bytes that are no code of this font: left as they are
                close_gap()
                kept.extend(data[at:g.start])
            if hit:
                gap -= g.advance
            else:
                close_gap()
                kept.extend(data[g.start:g.end])
            at = g.end
        if at < len(data):
            close_gap()
            kept.extend(data[at:])
        close_string()
    close_gap()

    out = []
    if op == '"':
        out += [ContentStreamInstruction([a[0]], Operator("Tw")), ContentStreamInstruction([a[1]], Operator("Tc"))]
    if op in ("'", '"'):
        out.append(ContentStreamInstruction([], Operator("T*")))
    # glyphs are in drawing order: the first is the operator's first glyph
    opened_by_glyph = all(isinstance(it, pikepdf.String) for it in items[:glyphs[0].item])
    stays = next((n for n, el in enumerate(new) if isinstance(el, pikepdf.String)), None)
    if opened_by_glyph and 0 in hits and stays:
        out.append(ContentStreamInstruction([Array(new[:stays])], Operator("TJ")))
        new = new[stays:]
    out.append(ContentStreamInstruction([Array(new)], Operator("TJ")))
    return out


def _without_copies(ins):
    tag, props = ins.operands[0], ins.operands[1]
    left = Dictionary()
    for key in props.keys():
        if key not in TEXT_COPIES:
            left[key] = props[key]
    return ContentStreamInstruction([tag, left], Operator("BDC"))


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
    old = resources.get("/XObject") if resources is not None else None
    used = set(old.keys()) if old is not None else set()
    n = 1
    while f"/ExpungeR{n}" in used or f"/ExpungeR{n}" in taken:
        n += 1
    taken.add(f"/ExpungeR{n}")
    return f"/ExpungeR{n}"


def _drawn(instructions) -> set[str]:
    return {str(ins.operands[0]) for ins in instructions if str(ins.operator) == "Do"}


def _borrows(content: Content) -> set[str]:
    """The names an unchanged content draws by, with those of the forms in it
    that have no /Resources of their own and so look theirs up in its."""
    out = _drawn(content.instructions)
    for use in content.forms:
        if use.obj.get("/Resources") is None:
            out |= _borrows(use.content)
    return out


def _build(pdf: pikepdf.Pdf, plan: _Plan, done: Removal) -> tuple[bytes, dict[str, pikepdf.Object], set[str]]:
    """The new stream for this plan's content, the new forms and images it
    draws under the names it now draws them by, and every name its
    resources must still hold. Makes objects; changes none."""
    content = plan.content
    renamed: dict[int, str] = {}
    added: dict[str, pikepdf.Object] = {}
    taken: set[str] = set()
    needed: set[str] = set()
    for use, child in plan.children:
        own = use.obj.get("/Resources") is not None
        if not child.changed:
            if not own:
                needed |= _borrows(child.content)
            continue
        data, inner, wanted = _build(pdf, child, done)
        form = pdf.make_stream(data)
        for key in use.obj.keys():
            if key not in NOT_COPIED:
                form[key] = use.obj[key]
        if own or inner:
            form["/Resources"] = _own_resources(child.content.resources, inner, wanted)
        else:
            needed |= wanted
        name = _fresh_name(content.resources, taken)
        renamed[use.instruction_index], added[name] = name, form
        done.forms += 1
        done.replaced.append(use.obj)
    for op, image in plan.images.items():
        name = _fresh_name(content.resources, taken)
        renamed[op], added[name] = name, image
    out = []
    for k, ins in enumerate(content.instructions):
        if k in plan.cut:
            continue
        if k in plan.shows:
            out.extend(_reshow(ins, *plan.shows[k]))
        elif k in renamed:
            out.append(ContentStreamInstruction([Name(renamed[k])], Operator("Do")))
        elif k in plan.strip:
            out.append(_without_copies(ins))
        else:
            out.append(ins)
    return pikepdf.unparse_content_stream(out), added, needed | _drawn(out)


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
    done = Removal()
    if not boxes:
        return done
    content = layout(page, fonts) if content is None else content
    done.cannot += [w for w in content.all_unsupported() if text or w not in OF_TEXT]
    plan = _plan(content, boxes, share, done.cannot, text)
    done.cannot = sorted(set(done.cannot))
    done.glyphs = plan.glyphs
    if done.cannot:
        return done
    _plan_rest(pdf, plan, boxes, images, drawings, done)
    if not plan.changed:
        return done
    data, added, needed = _build(pdf, plan, done)
    stream = pdf.make_stream(data)
    page.obj["/Resources"] = _own_resources(page_resources(page), added, needed)
    page.obj["/Contents"] = stream
    return done


def remove_text(pdf: pikepdf.Pdf, page: pikepdf.Page, boxes: list[Box], fonts: Fonts, *,
                share: float = UNDER) -> Removal:
    """`remove`, the text only."""
    return remove(pdf, page, boxes, fonts, images=KEEP, drawings=False, share=share)
