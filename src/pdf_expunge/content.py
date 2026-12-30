# Adapted from EmbedPDF's CloudPDF Runtime Additions, core/fpdfapi/edit/cpdf_text_redactor.cpp
# Copyright 2025-2026 CloudPDF LTD, SPDX-License-Identifier: Apache-2.0
# Changed: rewritten in Python on pikepdf, pdfminer.six and PDFium.
# See NOTICE and THIRD_PARTY_LICENSES.
"""Where every glyph of a PDF page lands, read from its drawing instructions.

pikepdf parses a page's content stream into instructions; `layout()` walks
them, tracking only what positions text, and returns one `Glyph` per
character code with the instruction, operand and bytes it came from, so a
later step can take the codes under a box out of that operand and nothing
else. Images, forms and paths are recorded with where they are drawn.

The method is EmbedPDF's: character
codes and the font's width table, never Unicode, so a subset font without
/ToUnicode and a Type0 font are measured like any other. Splitting bytes
into codes, widths and descent come from pdfminer's font objects, the ones
pdfplumber measures with, so a cell here is the box pdfplumber reports for
that character. Text positioning follows the PDF specification (ISO 32000,
9.4), which pdfminer does not everywhere.

A Type3 font's glyphs are little drawings of their own. Along the line they
are measured like any font's; a glyph's cell is its own ink, the points of
the paths its procedure paints: the font's box and the
procedure's `d1` box say nothing reliable about where the ink is.

Nothing here changes a file.
"""
from __future__ import annotations

import io
import math
from dataclasses import dataclass, field

import pikepdf
from pdfminer.cmapdb import IdentityCMap, IdentityCMapByte
from pdfminer.pdfdocument import PDFDocument
from pdfminer.pdffont import PDFCIDFont, PDFFont, PDFType3Font
from pdfminer.pdfinterp import PDFResourceManager
from pdfminer.pdfparser import PDFParser

Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
MAX_FORM_DEPTH = 20          # PDFium stops at 40; real files nest 1 or 2 deep
TEXT_SHOW = ("Tj", "TJ", "'", '"')
TEXT_COPIES = ("/ActualText", "/Alt", "/E")
PATH_BUILD = ("m", "l", "c", "v", "y", "re", "h")
PATH_PAINT = ("S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "n")
PATH_STROKES = ("S", "s", "B", "B*", "b", "b*")
PATH_FILLS = ("f", "F", "f*", "B", "B*", "b", "b*")
SOFT_MASK = "text or a picture inside a soft mask"
# what a Type3 glyph's procedure may hold for its ink to be measured: paths,
# their colours and line settings, and its own matrices
TYPE3_PLAIN = frozenset(PATH_BUILD + PATH_PAINT + (
    "W", "W*", "q", "Q", "cm", "w", "J", "j", "M", "d", "i", "ri", "d0", "d1",
    "g", "G", "rg", "RG", "k", "K", "cs", "CS", "sc", "SC", "scn", "SCN"))


def mult(m1: Matrix, m0: Matrix) -> Matrix:
    """m1 applied first, then m0."""
    a1, b1, c1, d1, e1, f1 = m1
    a0, b0, c0, d0, e0, f0 = m0
    return (a0 * a1 + c0 * b1, b0 * a1 + d0 * b1, a0 * c1 + c0 * d1, b0 * c1 + d0 * d1,
            a0 * e1 + c0 * f1 + e0, b0 * e1 + d0 * f1 + f0)


def apply(m: Matrix, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return a * x + c * y + e, b * x + d * y + f


@dataclass(slots=True)
class Glyph:
    """One character code as drawn. `quad` is its cell on the page (PDF user
    space): the four corners, start-bottom, end-bottom, end-top, start-top
    along the line, from the origin to origin + width and from the font's
    descent up one font size (a Type3 glyph's: see `blank` below). `advance` is what the code moved the line on
    by, in thousandths of the font size, character and word spacing
    included: the TJ number that stands in for it is `-advance`."""
    op: int                  # index of the instruction in its stream
    item: int                # index of the string in a TJ array (0 for Tj ' ")
    start: int               # the code's bytes within that string
    end: int
    cid: int
    quad: tuple[tuple[float, float], ...]
    origin: tuple[float, float]     # the glyph's origin on the page, text rise included
    advance: float
    render: int              # text rendering mode (3 invisible, 4-7 also clip)
    font: PDFFont
    # Drawn after a code the font gives no width, with nothing since to say
    # where the line is: readers disagree on how far such a code moves it
    # (pdfminer: not at all; PDFium: a space), so this place is a guess.
    unsure: bool = False
    # The doubtful run it is in: a code the font gives no width and every
    # glyph after it until the line is placed afresh. 0: in none.
    run: int = 0
    # A Type3 glyph only. Its `quad` is its ink, or `line` when it
    # paints nothing (`blank`: a space). `line` is its cell as other fonts
    # have one: its advance wide, from the font's lowest ink to its
    # tallest. `plumber`: the box pdfminer, and so pdfplumber, gives the
    # character, which is not where it is drawn.
    blank: bool = False
    line: tuple[tuple[float, float], ...] | None = None
    plumber: tuple[float, float, float, float] | None = None

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        xs, ys = [p[0] for p in self.quad], [p[1] for p in self.quad]
        return min(xs), min(ys), max(xs), max(ys)


@dataclass(slots=True)
class Use:
    """A form or an image drawn by an instruction."""
    op: int
    name: str | None         # resource name; None for an inline image
    obj: object              # the pikepdf stream (or the inline image)
    ctm: Matrix              # form: its own space to the page; image: unit square to the page
    content: Content | None = None       # a form's own content


@dataclass(slots=True)
class Drawn:
    """One path: the instructions that build it, `start` to `end`, the last
    being the one that paints it. `bbox` is around its points on the page
    (PDF user space), curve control points included and, for a stroke, half
    the line width on every side: never smaller than what is painted."""
    start: int
    end: int
    bbox: tuple[float, float, float, float]
    paint: str               # the painting operator; "n" paints nothing
    clip: bool               # also sets the clip (W, W*)
    clean: bool              # nothing but path instructions between start and end


@dataclass
class Content:
    """One content stream (a page's, or a form's) as read."""
    instructions: list
    glyphs: list[Glyph] = field(default_factory=list)
    forms: list[Use] = field(default_factory=list)
    images: list[Use] = field(default_factory=list)
    # images a tiling pattern draws where a path is painted with it: listed,
    # never rewritten (`op` is the painting instruction, `ctm` as an image's)
    pattern_images: list[Use] = field(default_factory=list)
    paths: list[Drawn] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)    # why a box here cannot be honoured
    resources: object = None     # the /Resources its names were looked up in
    # marked content that carries a copy of its text (/ActualText, /Alt, /E):
    # (the BDC's instruction, its EMC's, whether the copy is written in the BDC itself)
    tagged: list[tuple[int, int, bool]] = field(default_factory=list)

    def all_glyphs(self):
        """Every glyph in drawing order, forms entered where they are drawn."""
        forms, done = sorted(self.forms, key=lambda u: u.op), 0
        for g in self.glyphs:
            while done < len(forms) and forms[done].op < g.op:
                yield from forms[done].content.all_glyphs()
                done += 1
            yield g
        for use in forms[done:]:
            yield from use.content.all_glyphs()

    def all_unsupported(self) -> list[str]:
        return self.unsupported + [w for u in self.forms for w in u.content.all_unsupported()]


@dataclass(slots=True)
class Type3Ink:
    """Where a Type3 font's glyphs put their ink, in text space at size 1
    (glyph space through the font's matrix): per character code the box
    around the points of the paths its procedure paints, None for one that
    paints nothing; and the lowest and the tallest ink of the whole font."""
    boxes: dict[int, tuple[float, float, float, float] | None]
    low: float
    high: float


def _type3_ink(font: pikepdf.Object) -> Type3Ink | None:
    """The ink of a Type3 font's glyphs, or None when it cannot be measured
    with certainty: a matrix that turns or slants, an encoding without its
    glyph names, or a procedure that holds anything but paths (an image,
    text, a form, a shading, a pattern, a graphics state)."""
    try:
        fm = _matrix(font.get("/FontMatrix"))
        if len(fm) != 6 or fm[1] or fm[2] or not fm[0] or not fm[3]:
            return None
        enc = font.get("/Encoding")
        if not isinstance(enc, pikepdf.Dictionary) or enc.get("/BaseEncoding") is not None:
            return None
        names, code = {}, 0
        for it in enc.get("/Differences") or ():
            if isinstance(it, pikepdf.Name):
                names[code] = str(it)
                code += 1
            else:
                code = int(it)
        procs = font.get("/CharProcs")
        boxes: dict[int, tuple[float, float, float, float] | None] = {}
        for code, name in names.items():
            proc = procs.get(name) if procs is not None else None
            ink = _painted(proc) if proc is not None else None
            if ink is None:
                boxes[code] = None
                continue
            xs = sorted((ink[0] * fm[0] + fm[4], ink[2] * fm[0] + fm[4]))
            ys = sorted((ink[1] * fm[3] + fm[5], ink[3] * fm[3] + fm[5]))
            boxes[code] = (xs[0], ys[0], xs[1], ys[1])
        inked = [b for b in boxes.values() if b is not None]
        return Type3Ink(boxes, min((b[1] for b in inked), default=0.0), max((b[3] for b in inked), default=0.0))
    except _NotPlain:
        return None
    except Exception:
        return None


class _NotPlain(Exception):
    pass


def _painted(proc) -> tuple[float, float, float, float] | None:
    """The box around every path a glyph procedure paints, in glyph space,
    half the line width more for a stroke; None when it paints nothing.
    Raises `_NotPlain` for a procedure that holds more than paths."""
    m, lw = IDENTITY, 1.0
    stack: list[tuple[Matrix, float]] = []
    pts: list[tuple[float, float]] = []
    out: list[float] = []
    for ins in pikepdf.parse_content_stream(proc):
        op = str(ins.operator)
        if op not in TYPE3_PLAIN or isinstance(ins, pikepdf.ContentStreamInlineImage):
            raise _NotPlain(op)
        a = ins.operands
        if op in ("scn", "SCN") and a and isinstance(a[-1], pikepdf.Name):
            raise _NotPlain("pattern")
        if op == "q":
            stack.append((m, lw))
        elif op == "Q":
            if stack:
                m, lw = stack.pop()
        elif op == "cm":
            m = mult(_matrix(a), m)
        elif op == "w":
            lw = abs(_num(a[0]))
        elif op in PATH_BUILD:
            v = [_num(x) for x in a]
            if op == "re":
                x, y, w, h = v
                v = [x, y, x + w, y, x + w, y + h, x, y + h]
            pts += [apply(m, v[i], v[i + 1]) for i in range(0, len(v) - 1, 2)]
        elif op in PATH_PAINT:
            if op != "n" and pts:
                grow = lw / 2.0 * _stretch(m) if op in PATH_STROKES else 0.0
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                box = (min(xs) - grow, min(ys) - grow, max(xs) + grow, max(ys) + grow)
                out = list(box) if not out else [min(out[0], box[0]), min(out[1], box[1]),
                                                 max(out[2], box[2]), max(out[3], box[3])]
            pts = []
    return tuple(out) if out else None       # type: ignore[return-value]


class Fonts:
    """pdfminer's font object for a font in the file pikepdf has open: the
    same object number, read by pdfminer from the same bytes."""

    def __init__(self, pdf_bytes: bytes):
        self._doc = PDFDocument(PDFParser(io.BytesIO(pdf_bytes)))
        self._rm = PDFResourceManager(caching=True)
        self._type3: dict[int, Type3Ink | None] = {}

    def type3(self, font: pikepdf.Object) -> Type3Ink | None:
        """The ink of this Type3 font's glyphs (`_type3_ink`), read once."""
        num, _gen = font.objgen
        if num not in self._type3:
            self._type3[num] = _type3_ink(font)
        return self._type3[num]

    def get(self, font: pikepdf.Object) -> PDFFont | None:
        num, _gen = font.objgen
        if not num:
            return None      # a font written inside the resources, with no number
        try:
            return self._rm.get_font(num, self._doc.getobj(num))
        except Exception:
            return None


def code_width(font: PDFFont) -> int | None:
    """Bytes per character code, or None when the font's CMap has codes of
    several lengths (not handled yet)."""
    if not isinstance(font, PDFCIDFont):
        return 1
    cmap = font.cmap
    if isinstance(cmap, IdentityCMapByte):
        return 1
    if isinstance(cmap, IdentityCMap):
        return 2
    return None


def why_unsupported(font: PDFFont | None) -> str | None:
    if font is None:
        return "font not readable"
    if isinstance(font, PDFType3Font):
        return "Type3 font"
    if font.is_vertical():
        return "vertical writing"
    if code_width(font) is None:
        return "CMap with codes of several lengths"
    return None


def _num(x) -> float:
    return float(x)


def _matrix(obj) -> Matrix:
    if obj is None:
        return IDENTITY
    return tuple(float(v) for v in obj)       # type: ignore[return-value]


@dataclass
class _State:
    """The part of the graphics state that positions text; saved by q, restored by Q."""
    ctm: Matrix
    font: PDFFont | None = None
    font_why: str | None = "no font set"
    size: float = 0.0
    tc: float = 0.0          # character spacing
    tw: float = 0.0          # word spacing
    th: float = 1.0          # horizontal scaling, 1 = 100
    tl: float = 0.0          # leading
    rise: float = 0.0
    render: int = 0
    lw: float = 1.0          # line width
    ink: Type3Ink | None = None      # the font's, when it is a Type3 font that can be measured
    fill: object = None      # the tiling pattern set as the fill colour, if one is
    stroke: object = None    # and as the stroke colour

    def copy(self) -> _State:
        return _State(self.ctm, self.font, self.font_why, self.size, self.tc, self.tw, self.th, self.tl,
                      self.rise, self.render, self.lw, self.ink, self.fill, self.stroke)


def page_resources(page: pikepdf.Page) -> pikepdf.Object | None:
    """The page's /Resources, its own or the nearest ancestor's."""
    node = page.obj
    for _ in range(64):
        res = node.get("/Resources")
        if res is not None:
            return res
        node = node.get("/Parent")
        if node is None:
            return None
    return None


def visible_box(page: pikepdf.Page) -> tuple[float, float, float, float]:
    """The part of the page that is shown, in PDF user space: the CropBox cut
    down to the MediaBox, each the page's own or inherited from the page tree."""
    mb, cb = [float(v) for v in page.mediabox], [float(v) for v in page.cropbox]
    return (max(min(cb[0], cb[2]), min(mb[0], mb[2])), max(min(cb[1], cb[3]), min(mb[1], mb[3])),
            min(max(cb[0], cb[2]), max(mb[0], mb[2])), min(max(cb[1], cb[3]), max(mb[1], mb[3])))


def layout(page: pikepdf.Page, fonts: Fonts) -> Content:
    """The page's content, with every glyph, form and image placed in PDF
    user space (the page's own coordinates, before /Rotate)."""
    return _walk(pikepdf.parse_content_stream(page), page_resources(page), IDENTITY, fonts, 0, frozenset())


def _walk(instructions: list, resources, ctm: Matrix, fonts: Fonts, depth: int, chain: frozenset) -> Content:
    out = Content(instructions, resources=resources)
    st = _State(ctm)
    stack: list[_State] = []
    marks: list[tuple[int, bool, bool]] = []
    tm = tlm = IDENTITY
    doubt = False            # see Glyph.unsure; cleared wherever the line is placed afresh
    runs = 0                 # see Glyph.run
    path: list | None = None     # the path being built: [start, points, clip, clean]
    tiles: dict = {}             # a tiling pattern's images, read once: see _pattern_images
    if _pattern_with_text(resources):
        out.unsupported.append("text or a picture inside a pattern")

    def res(kind: str, name):
        try:
            return resources[kind][name]
        except Exception:
            return None

    def set_font(obj, size) -> None:
        st.size = _num(size)
        st.font = fonts.get(obj) if obj is not None else None
        st.font_why = why_unsupported(st.font)
        st.ink = None
        if st.font_why == "Type3 font":
            st.ink = fonts.type3(obj)
            if st.ink is not None:
                st.font_why = None

    def next_line(tx: float, ty: float) -> None:
        nonlocal tm, tlm, doubt
        tlm = mult((1.0, 0.0, 0.0, 1.0, tx, ty), tlm)
        tm = tlm
        doubt = False

    def show(op_index: int, items) -> None:
        """Lay out a TJ array: strings and numbers."""
        nonlocal tm, doubt, runs
        if st.font_why:
            if any(isinstance(it, (pikepdf.String, bytes)) and len(bytes(it)) for it in items):
                out.unsupported.append(st.font_why)
            return
        font, fs, th, ink = st.font, st.size, st.th, st.ink
        if not fs:
            out.unsupported.append("font size zero")
            return
        n = code_width(font)
        descent = font.get_descent() * fs + st.rise
        for i, it in enumerate(items):
            if not isinstance(it, (pikepdf.String, bytes)):
                tm = mult((1.0, 0.0, 0.0, 1.0, -_num(it) / 1000.0 * fs * th, 0.0), tm)
                continue
            data = bytes(it)
            for pos in range(0, len(data) - n + 1, n):
                cid = data[pos] if n == 1 else int.from_bytes(data[pos:pos + n], "big")
                w = font.char_width(cid)               # in units of the font size
                trm = mult(tm, st.ctm)
                width = w * fs * th
                quad = (apply(trm, 0.0, descent), apply(trm, width, descent),
                        apply(trm, width, descent + fs), apply(trm, 0.0, descent + fs))
                space = st.tw if (n == 1 and cid == 32) else 0.0
                if w == 0 and not doubt:
                    runs += 1
                more = {}
                if ink is not None:
                    xs, ys = [p[0] for p in quad], [p[1] for p in quad]
                    more["plumber"] = (min(xs), min(ys), max(xs), max(ys))

                    def at(u: float, v: float, trm=trm) -> tuple[float, float]:
                        return apply(trm, u * fs * th, v * fs + st.rise)
                    more["line"] = (at(0.0, ink.low), at(w, ink.low), at(w, ink.high), at(0.0, ink.high))
                    box = ink.boxes.get(cid)
                    more["blank"] = box is None
                    quad = more["line"] if box is None else (at(box[0], box[1]), at(box[2], box[1]),
                                                             at(box[2], box[3]), at(box[0], box[3]))
                out.glyphs.append(Glyph(op_index, i, pos, pos + n, cid, quad, apply(trm, 0.0, st.rise),
                                        w * 1000.0 + 1000.0 * (st.tc + space) / fs, st.render, font, doubt,
                                        runs if doubt or w == 0 else 0, **more))
                doubt = doubt or w == 0
                tm = mult((1.0, 0.0, 0.0, 1.0, (w * fs + st.tc + space) * th, 0.0), tm)

    for k, ins in enumerate(instructions):
        op = str(ins.operator)
        a = ins.operands if not isinstance(ins, pikepdf.ContentStreamInlineImage) else ()
        if op in PATH_BUILD:
            if path is None:
                path = [k, [], False, True]
            try:
                v = [_num(x) for x in a]
                if op == "re":
                    x, y, w, h = v
                    v = [x, y, x + w, y, x + w, y + h, x, y + h]
                if len(v) % 2:
                    raise ValueError(op)
                path[1] += [apply(st.ctm, v[i], v[i + 1]) for i in range(0, len(v), 2)]
            except (TypeError, ValueError):
                path[3] = False
            continue
        if op in ("W", "W*"):
            if path is not None:
                path[2] = True
            continue
        if op in PATH_PAINT:
            if path is not None and path[1]:
                xs, ys = [p[0] for p in path[1]], [p[1] for p in path[1]]
                grow = st.lw / 2.0 * _stretch(st.ctm) if op in PATH_STROKES else 0.0
                out.paths.append(Drawn(path[0], k, (min(xs) - grow, min(ys) - grow, max(xs) + grow, max(ys) + grow),
                                       op, path[2], path[3]))
                for pattern in ((st.fill,) if op in PATH_FILLS else ()) + ((st.stroke,) if op in PATH_STROKES else ()):
                    if pattern is not None:
                        out.pattern_images += _pattern_images(pattern, resources, ctm, path[1], k, fonts, depth,
                                                              chain, tiles)
            path = None
            continue
        if path is not None:
            path[3] = False          # something else inside a path: not ours to judge
        try:
            if op == "q":
                stack.append(st.copy())
            elif op == "Q":
                if stack:
                    st = stack.pop()
            elif op == "cm":
                st.ctm = mult(_matrix(a), st.ctm)
            elif op == "BT":
                tm = tlm = IDENTITY
                doubt = False
            elif op == "Tf":
                set_font(res("/Font", a[0]), a[1])
            elif op == "w":
                st.lw = abs(_num(a[0]))
            elif op in ("scn", "sc"):
                st.fill = _tiling(res("/Pattern", a[-1])) if a and isinstance(a[-1], pikepdf.Name) else None
            elif op in ("SCN", "SC"):
                st.stroke = _tiling(res("/Pattern", a[-1])) if a and isinstance(a[-1], pikepdf.Name) else None
            elif op in ("g", "rg", "k", "cs"):
                st.fill = None
            elif op in ("G", "RG", "K", "CS"):
                st.stroke = None
            elif op == "gs":
                gs = res("/ExtGState", a[0])
                if gs is not None and gs.get("/Font") is not None:
                    set_font(gs["/Font"][0], gs["/Font"][1])
                if gs is not None and gs.get("/LW") is not None:
                    st.lw = abs(_num(gs["/LW"]))
                if gs is not None and _draws_text_or_picture(gs.get("/SMask")) and SOFT_MASK not in out.unsupported:
                    out.unsupported.append(SOFT_MASK)
            elif op == "Tc":
                st.tc = _num(a[0])
            elif op == "Tw":
                st.tw = _num(a[0])
            elif op == "Tz":
                st.th = _num(a[0]) / 100.0
            elif op == "TL":
                st.tl = _num(a[0])
            elif op == "Ts":
                st.rise = _num(a[0])
            elif op == "Tr":
                st.render = int(_num(a[0]))
            elif op == "Td":
                next_line(_num(a[0]), _num(a[1]))
            elif op == "TD":
                st.tl = -_num(a[1])
                next_line(_num(a[0]), _num(a[1]))
            elif op == "Tm":
                tm = tlm = _matrix(a)
                doubt = False
            elif op == "T*":
                next_line(0.0, -st.tl)
            elif op == "Tj":
                show(k, [a[0]])
            elif op == "TJ":
                show(k, list(a[0]))
            elif op == "'":
                next_line(0.0, -st.tl)
                show(k, [a[0]])
            elif op == '"':
                st.tw, st.tc = _num(a[0]), _num(a[1])
                next_line(0.0, -st.tl)
                show(k, [a[2]])
            elif op == "Do":
                x = res("/XObject", a[0])
                if x is None:
                    continue
                sub = str(x.get("/Subtype"))
                if sub == "/Image":
                    out.images.append(Use(k, str(a[0]), x, st.ctm))
                elif sub == "/Form":
                    use = Use(k, str(a[0]), x, mult(_matrix(x.get("/Matrix")), st.ctm))
                    key = x.objgen
                    if depth >= MAX_FORM_DEPTH or key in chain:
                        use.content = Content([], unsupported=["form nested too deep or inside itself"])
                    else:
                        inner = x.get("/Resources")
                        use.content = _walk(pikepdf.parse_content_stream(x), inner if inner is not None else resources,
                                            use.ctm, fonts, depth + 1, chain | {key})
                    out.forms.append(use)
            elif op == "INLINE IMAGE":
                out.images.append(Use(k, None, ins, st.ctm))
            elif op == "BMC":
                marks.append((k, False, True))
            elif op == "BDC":
                props, inline = a[1], True
                if isinstance(props, pikepdf.Name):
                    props, inline = res("/Properties", props), False
                copies = props is not None and any(key in props for key in TEXT_COPIES)
                marks.append((k, copies, inline))
            elif op == "EMC" and marks:
                start, copies, inline = marks.pop()
                if copies:
                    out.tagged.append((start, k, inline))
        except (IndexError, TypeError, ValueError, KeyError) as e:
            out.unsupported.append(f"instruction {op!r} not as expected ({type(e).__name__})")
    for start, copies, inline in marks:          # never closed: to the end of the stream
        if copies:
            out.tagged.append((start, len(instructions), inline))
    return out


def _tiling(pattern):
    """The pattern if it is a tiling pattern (a stream of its own drawing)."""
    return pattern if isinstance(pattern, pikepdf.Stream) else None


def _inverse(m: Matrix) -> Matrix | None:
    a, b, c, d, e, f = m
    det = a * d - b * c
    if abs(det) < 1e-12:
        return None
    return (d / det, -b / det, -c / det, a / det, (c * f - d * e) / det, (b * e - a * f) / det)


def _pattern_images(pattern, resources, base: Matrix, points: list, op: int, fonts: Fonts, depth: int,
                    chain: frozenset, tiles: dict) -> list[Use]:
    """The images a tiling pattern draws where a path painted with it lies,
    once for each painting. A path no wider and no taller than the pattern's
    step lists the tiles it touches; a larger one lists one tile, the one at
    the pattern's origin. The pattern's space is the default space of the
    stream that uses it (`base`), whatever the matrix when it is painted."""
    key = pattern.objgen
    if key not in tiles:
        found: list[Use] = []
        if depth < MAX_FORM_DEPTH and key not in chain:
            try:
                inner = pattern.get("/Resources")
                content = _walk(pikepdf.parse_content_stream(pattern), inner if inner is not None else resources,
                                IDENTITY, fonts, depth + 1, chain | {key})
                todo = [content]
                while todo:
                    c = todo.pop()
                    found += c.images
                    todo += [u.content for u in c.forms]
            except Exception:
                found = []
        tiles[key] = found
    if not tiles[key]:
        return []
    try:
        m = mult(_matrix(pattern.get("/Matrix")), base)
        xstep, ystep = abs(_num(pattern.get("/XStep"))), abs(_num(pattern.get("/YStep")))
    except (TypeError, ValueError):
        return []
    cells = [(0, 0)]
    back = _inverse(m)
    if back is not None and xstep and ystep:
        inside = [apply(back, x, y) for x, y in points]
        x0, x1 = min(p[0] for p in inside), max(p[0] for p in inside)
        y0, y1 = min(p[1] for p in inside), max(p[1] for p in inside)
        eps = 1e-6
        if x1 - x0 <= xstep + eps and y1 - y0 <= ystep + eps:
            cells = [(i, j)
                     for i in range(math.floor((x0 + eps) / xstep), max(math.ceil((x1 - eps) / xstep),
                                                                         math.floor((x0 + eps) / xstep) + 1))
                     for j in range(math.floor((y0 + eps) / ystep), max(math.ceil((y1 - eps) / ystep),
                                                                         math.floor((y0 + eps) / ystep) + 1))]
    return [Use(op, use.name, use.obj, mult(mult(use.ctm, (1.0, 0.0, 0.0, 1.0, i * xstep, j * ystep)), m))
            for i, j in cells for use in tiles[key]]


def _stretch(m: Matrix) -> float:
    """The most a matrix lengthens anything (its larger singular value)."""
    a, b, c, d = m[:4]
    t, det = a * a + b * b + c * c + d * d, a * d - b * c
    return ((t + max(t * t - 4.0 * det * det, 0.0) ** 0.5) / 2.0) ** 0.5


def _draws_text_or_picture(mask) -> bool:
    """A soft mask of the graphics state whose form draws text, an image or
    another form: it shows on the page as a shape, and this walk does not
    enter it."""
    try:
        form = mask.get("/G") if isinstance(mask, pikepdf.Dictionary) else None
        return form is not None and any(str(i.operator) in TEXT_SHOW + ("Do", "INLINE IMAGE")
                                        for i in pikepdf.parse_content_stream(form))
    except Exception:
        return True


def _pattern_with_text(resources) -> bool:
    """A tiling pattern in these resources that draws text or a picture: it
    paints where it is used as a colour, which this walk does not follow."""
    try:
        patterns = resources.get("/Pattern") if resources is not None else None
        for name in (patterns.keys() if patterns is not None else ()):
            pattern = patterns[name]
            if isinstance(pattern, pikepdf.Stream) and any(
                    str(i.operator) in TEXT_SHOW + ("Do", "INLINE IMAGE")
                    for i in pikepdf.parse_content_stream(pattern)):
                return True
    except Exception:
        return True
    return False
