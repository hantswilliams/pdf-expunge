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
    instruction_index: int   # index of the instruction in its stream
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
    instruction_index: int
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
    # never rewritten (`instruction_index` is the painting instruction's, `ctm` as an image's)
    pattern_images: list[Use] = field(default_factory=list)
    paths: list[Drawn] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)    # why a box here cannot be honoured
    resources: object = None     # the /Resources its names were looked up in
    # marked content that carries a copy of its text (/ActualText, /Alt, /E):
    # (the BDC's instruction, its EMC's, whether the copy is written in the BDC itself)
    tagged: list[tuple[int, int, bool]] = field(default_factory=list)

    def all_glyphs(self):
        """Every glyph in drawing order, forms entered where they are drawn."""
        forms, done = sorted(self.forms, key=lambda form: form.instruction_index), 0
        for glyph in self.glyphs:
            while done < len(forms) and forms[done].instruction_index < glyph.instruction_index:
                yield from forms[done].content.all_glyphs()
                done += 1
            yield glyph
        for use in forms[done:]:
            yield from use.content.all_glyphs()

    def all_unsupported(self) -> list[str]:
        return self.unsupported + [reason for form in self.forms for reason in form.content.all_unsupported()]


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
        font_matrix = _matrix(font.get("/FontMatrix"))
        if len(font_matrix) != 6 or font_matrix[1] or font_matrix[2] or not font_matrix[0] or not font_matrix[3]:
            return None
        encoding = font.get("/Encoding")
        if not isinstance(encoding, pikepdf.Dictionary) or encoding.get("/BaseEncoding") is not None:
            return None
        names, code = {}, 0
        for item in encoding.get("/Differences") or ():
            if isinstance(item, pikepdf.Name):
                names[code] = str(item)
                code += 1
            else:
                code = int(item)
        procedures = font.get("/CharProcs")
        boxes: dict[int, tuple[float, float, float, float] | None] = {}
        for code, name in names.items():
            procedure = procedures.get(name) if procedures is not None else None
            ink = _painted(procedure) if procedure is not None else None
            if ink is None:
                boxes[code] = None
                continue
            xs = sorted((ink[0] * font_matrix[0] + font_matrix[4], ink[2] * font_matrix[0] + font_matrix[4]))
            ys = sorted((ink[1] * font_matrix[3] + font_matrix[5], ink[3] * font_matrix[3] + font_matrix[5]))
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
    matrix, line_width = IDENTITY, 1.0
    stack: list[tuple[Matrix, float]] = []
    points: list[tuple[float, float]] = []
    out: list[float] = []
    for instruction in pikepdf.parse_content_stream(proc):
        operator = str(instruction.operator)
        if operator not in TYPE3_PLAIN or isinstance(instruction, pikepdf.ContentStreamInlineImage):
            raise _NotPlain(operator)
        operands = instruction.operands
        if operator in ("scn", "SCN") and operands and isinstance(operands[-1], pikepdf.Name):
            raise _NotPlain("pattern")
        if operator == "q":
            stack.append((matrix, line_width))
        elif operator == "Q":
            if stack:
                matrix, line_width = stack.pop()
        elif operator == "cm":
            matrix = mult(_matrix(operands), matrix)
        elif operator == "w":
            line_width = abs(_num(operands[0]))
        elif operator in PATH_BUILD:
            numbers = [_num(x) for x in operands]
            if operator == "re":
                x, y, w, h = numbers
                numbers = [x, y, x + w, y, x + w, y + h, x, y + h]
            points += [apply(matrix, numbers[i], numbers[i + 1]) for i in range(0, len(numbers) - 1, 2)]
        elif operator in PATH_PAINT:
            if operator != "n" and points:
                grow = line_width / 2.0 * _stretch(matrix) if operator in PATH_STROKES else 0.0
                xs, ys = [p[0] for p in points], [p[1] for p in points]
                box = (min(xs) - grow, min(ys) - grow, max(xs) + grow, max(ys) + grow)
                out = list(box) if not out else [min(out[0], box[0]), min(out[1], box[1]),
                                                 max(out[2], box[2]), max(out[3], box[3])]
            points = []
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
    font_size: float = 0.0
    char_spacing: float = 0.0        # Tc
    word_spacing: float = 0.0        # Tw
    horizontal_scale: float = 1.0    # Tz, 1 = 100
    leading: float = 0.0             # TL
    rise: float = 0.0
    render: int = 0
    line_width: float = 1.0
    ink: Type3Ink | None = None      # the font's, when it is a Type3 font that can be measured
    fill: object = None      # the tiling pattern set as the fill colour, if one is
    stroke: object = None    # and as the stroke colour

    def copy(self) -> _State:
        return _State(self.ctm, self.font, self.font_why, self.font_size, self.char_spacing, self.word_spacing,
                      self.horizontal_scale, self.leading, self.rise, self.render, self.line_width, self.ink,
                      self.fill, self.stroke)


@dataclass
class _Path:
    """The path being built, from its first instruction to the one that paints it."""
    start: int                                   # index of its first instruction
    points: list[tuple[float, float]] = field(default_factory=list)     # on the page
    clip: bool = False                           # also sets the clip (W, W*)
    clean: bool = True                           # nothing but path instructions so far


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
    def sorted_box(box) -> tuple[float, float, float, float]:
        x0, y0, x1, y1 = (float(v) for v in box)
        return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)

    media, crop = sorted_box(page.mediabox), sorted_box(page.cropbox)
    return (max(crop[0], media[0]), max(crop[1], media[1]), min(crop[2], media[2]), min(crop[3], media[3]))


def layout(page: pikepdf.Page, fonts: Fonts) -> Content:
    """The page's content, with every glyph, form and image placed in PDF
    user space (the page's own coordinates, before /Rotate)."""
    return _walk(pikepdf.parse_content_stream(page), page_resources(page), IDENTITY, fonts, 0, frozenset())


def _walk(instructions: list, resources, ctm: Matrix, fonts: Fonts, depth: int, chain: frozenset) -> Content:
    """One content stream read from first instruction to last: where each
    glyph, form, image and path lands on the page. `ctm`: the stream's own
    space to the page. `depth` and `chain`: how deep in forms this stream is,
    and the forms it is inside, so a form that draws itself is not followed."""
    out = Content(instructions, resources=resources)
    state = _State(ctm)
    state_stack: list[_State] = []                   # the states q saved
    tag_stack: list[tuple[int, bool, bool]] = []     # marked content still open: see Content.tagged
    # The two text matrices of the PDF specification (9.4.2). `text_matrix`
    # is where the next glyph is drawn: every glyph shown moves it along the
    # line. `text_line_matrix` is where the current line started: only the
    # operators that start a line (Td, TD, Tm, T*, ' and ") change it, and
    # they set `text_matrix` back to it. The two are equal at the start of a
    # line and differ once a glyph is shown.
    text_matrix = text_line_matrix = IDENTITY
    # True from a code the font gives no width until the line is placed
    # afresh: readers disagree on where the glyphs after such a code are
    # (see Glyph.unsure).
    doubt = False
    runs = 0                 # how many such doubtful runs have started (see Glyph.run)
    path: _Path | None = None
    tiles: dict = {}             # a tiling pattern's images, read once: see _pattern_images
    if _pattern_with_text(resources):
        out.unsupported.append("text or a picture inside a pattern")

    def resource(kind: str, name):
        try:
            return resources[kind][name]
        except Exception:
            return None

    def tiling_pattern(operands):
        """The tiling pattern a colour operator names, if it names one."""
        if operands and isinstance(operands[-1], pikepdf.Name):
            return _tiling(resource("/Pattern", operands[-1]))
        return None

    def set_font(obj, size) -> None:
        state.font_size = _num(size)
        state.font = fonts.get(obj) if obj is not None else None
        state.font_why = why_unsupported(state.font)
        state.ink = None
        if state.font_why == "Type3 font":
            state.ink = fonts.type3(obj)
            if state.ink is not None:
                state.font_why = None

    def next_line(tx: float, ty: float) -> None:
        nonlocal text_matrix, text_line_matrix, doubt
        text_line_matrix = mult((1.0, 0.0, 0.0, 1.0, tx, ty), text_line_matrix)
        text_matrix = text_line_matrix
        doubt = False

    def show(instruction_index: int, items) -> None:
        """Lay out a TJ array: strings and numbers."""
        nonlocal text_matrix, doubt, runs
        if state.font_why:
            if any(isinstance(item, (pikepdf.String, bytes)) and len(bytes(item)) for item in items):
                out.unsupported.append(state.font_why)
            return
        font, font_size, horizontal_scale, ink = state.font, state.font_size, state.horizontal_scale, state.ink
        if not font_size:
            out.unsupported.append("font size zero")
            return
        code_length = code_width(font)
        descent = font.get_descent() * font_size + state.rise
        for item_index, item in enumerate(items):
            if not isinstance(item, (pikepdf.String, bytes)):
                shift = -_num(item) / 1000.0 * font_size * horizontal_scale
                text_matrix = mult((1.0, 0.0, 0.0, 1.0, shift, 0.0), text_matrix)
                continue
            data = bytes(item)
            for pos in range(0, len(data) - code_length + 1, code_length):
                cid = data[pos] if code_length == 1 else int.from_bytes(data[pos:pos + code_length], "big")
                glyph_width = font.char_width(cid)               # in units of the font size
                trm = mult(text_matrix, state.ctm)       # text space to the page
                cell_width = glyph_width * font_size * horizontal_scale
                quad = (apply(trm, 0.0, descent), apply(trm, cell_width, descent),
                        apply(trm, cell_width, descent + font_size), apply(trm, 0.0, descent + font_size))
                space = state.word_spacing if (code_length == 1 and cid == 32) else 0.0
                if glyph_width == 0 and not doubt:
                    runs += 1
                type3_fields = {}
                if ink is not None:
                    xs, ys = [p[0] for p in quad], [p[1] for p in quad]
                    type3_fields["plumber"] = (min(xs), min(ys), max(xs), max(ys))

                    def at(u: float, v: float, trm=trm) -> tuple[float, float]:
                        return apply(trm, u * font_size * horizontal_scale, v * font_size + state.rise)
                    type3_fields["line"] = (at(0.0, ink.low), at(glyph_width, ink.low),
                                            at(glyph_width, ink.high), at(0.0, ink.high))
                    box = ink.boxes.get(cid)
                    type3_fields["blank"] = box is None
                    quad = type3_fields["line"] if box is None else (at(box[0], box[1]), at(box[2], box[1]),
                                                                     at(box[2], box[3]), at(box[0], box[3]))
                advance = glyph_width * 1000.0 + 1000.0 * (state.char_spacing + space) / font_size
                out.glyphs.append(Glyph(instruction_index, item_index, pos, pos + code_length, cid, quad,
                                        apply(trm, 0.0, state.rise), advance, state.render, font, doubt,
                                        runs if doubt or glyph_width == 0 else 0, **type3_fields))
                doubt = doubt or glyph_width == 0
                shift = (glyph_width * font_size + state.char_spacing + space) * horizontal_scale
                text_matrix = mult((1.0, 0.0, 0.0, 1.0, shift, 0.0), text_matrix)

    for index, instruction in enumerate(instructions):
        operator = str(instruction.operator)
        operands = instruction.operands if not isinstance(instruction, pikepdf.ContentStreamInlineImage) else ()
        if operator in PATH_BUILD:
            if path is None:
                path = _Path(index)
            try:
                numbers = [_num(x) for x in operands]
                if operator == "re":
                    x, y, w, h = numbers
                    numbers = [x, y, x + w, y, x + w, y + h, x, y + h]
                if len(numbers) % 2:
                    raise ValueError(operator)
                path.points += [apply(state.ctm, numbers[i], numbers[i + 1]) for i in range(0, len(numbers), 2)]
            except (TypeError, ValueError):
                path.clean = False
            continue
        if operator in ("W", "W*"):
            if path is not None:
                path.clip = True
            continue
        if operator in PATH_PAINT:
            if path is not None and path.points:
                xs, ys = [p[0] for p in path.points], [p[1] for p in path.points]
                grow = state.line_width / 2.0 * _stretch(state.ctm) if operator in PATH_STROKES else 0.0
                bbox = (min(xs) - grow, min(ys) - grow, max(xs) + grow, max(ys) + grow)
                out.paths.append(Drawn(path.start, index, bbox, operator, path.clip, path.clean))
                patterns = (((state.fill,) if operator in PATH_FILLS else ())
                            + ((state.stroke,) if operator in PATH_STROKES else ()))
                for pattern in patterns:
                    if pattern is not None:
                        out.pattern_images += _pattern_images(pattern, resources, ctm, path.points, index, fonts,
                                                              depth, chain, tiles)
            path = None
            continue
        if path is not None:
            path.clean = False          # something else inside a path: not ours to judge
        try:
            if operator == "q":
                state_stack.append(state.copy())
            elif operator == "Q":
                if state_stack:
                    state = state_stack.pop()
            elif operator == "cm":
                state.ctm = mult(_matrix(operands), state.ctm)
            elif operator == "BT":
                text_matrix = text_line_matrix = IDENTITY
                doubt = False
            elif operator == "Tf":
                set_font(resource("/Font", operands[0]), operands[1])
            elif operator == "w":
                state.line_width = abs(_num(operands[0]))
            elif operator in ("scn", "sc"):
                state.fill = tiling_pattern(operands)
            elif operator in ("SCN", "SC"):
                state.stroke = tiling_pattern(operands)
            elif operator in ("g", "rg", "k", "cs"):
                state.fill = None
            elif operator in ("G", "RG", "K", "CS"):
                state.stroke = None
            elif operator == "gs":
                ext_gstate = resource("/ExtGState", operands[0])
                if ext_gstate is not None and ext_gstate.get("/Font") is not None:
                    set_font(ext_gstate["/Font"][0], ext_gstate["/Font"][1])
                if ext_gstate is not None and ext_gstate.get("/LW") is not None:
                    state.line_width = abs(_num(ext_gstate["/LW"]))
                if (ext_gstate is not None and _draws_text_or_image(ext_gstate.get("/SMask"))
                        and SOFT_MASK not in out.unsupported):
                    out.unsupported.append(SOFT_MASK)
            elif operator == "Tc":
                state.char_spacing = _num(operands[0])
            elif operator == "Tw":
                state.word_spacing = _num(operands[0])
            elif operator == "Tz":
                state.horizontal_scale = _num(operands[0]) / 100.0
            elif operator == "TL":
                state.leading = _num(operands[0])
            elif operator == "Ts":
                state.rise = _num(operands[0])
            elif operator == "Tr":
                state.render = int(_num(operands[0]))
            elif operator == "Td":
                next_line(_num(operands[0]), _num(operands[1]))
            elif operator == "TD":
                state.leading = -_num(operands[1])
                next_line(_num(operands[0]), _num(operands[1]))
            elif operator == "Tm":
                text_matrix = text_line_matrix = _matrix(operands)
                doubt = False
            elif operator == "T*":
                next_line(0.0, -state.leading)
            elif operator == "Tj":
                show(index, [operands[0]])
            elif operator == "TJ":
                show(index, list(operands[0]))
            elif operator == "'":
                next_line(0.0, -state.leading)
                show(index, [operands[0]])
            elif operator == '"':
                state.word_spacing, state.char_spacing = _num(operands[0]), _num(operands[1])
                next_line(0.0, -state.leading)
                show(index, [operands[2]])
            elif operator == "Do":
                xobject = resource("/XObject", operands[0])
                if xobject is None:
                    continue
                subtype = str(xobject.get("/Subtype"))
                if subtype == "/Image":
                    out.images.append(Use(index, str(operands[0]), xobject, state.ctm))
                elif subtype == "/Form":
                    use = Use(index, str(operands[0]), xobject, mult(_matrix(xobject.get("/Matrix")), state.ctm))
                    key = xobject.objgen
                    if depth >= MAX_FORM_DEPTH or key in chain:
                        use.content = Content([], unsupported=["form nested too deep or inside itself"])
                    else:
                        inner = xobject.get("/Resources")
                        use.content = _walk(pikepdf.parse_content_stream(xobject),
                                            inner if inner is not None else resources,
                                            use.ctm, fonts, depth + 1, chain | {key})
                    out.forms.append(use)
            elif operator == "INLINE IMAGE":
                out.images.append(Use(index, None, instruction, state.ctm))
            elif operator == "BMC":
                tag_stack.append((index, False, True))
            elif operator == "BDC":
                props, inline = operands[1], True
                if isinstance(props, pikepdf.Name):
                    props, inline = resource("/Properties", props), False
                copies = props is not None and any(key in props for key in TEXT_COPIES)
                tag_stack.append((index, copies, inline))
            elif operator == "EMC" and tag_stack:
                start, copies, inline = tag_stack.pop()
                if copies:
                    out.tagged.append((start, index, inline))
        except (IndexError, TypeError, ValueError, KeyError) as e:
            out.unsupported.append(f"instruction {operator!r} not as expected ({type(e).__name__})")
    for start, copies, inline in tag_stack:          # never closed: to the end of the stream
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


def _pattern_images(pattern, resources, base: Matrix, points: list, instruction_index: int, fonts: Fonts, depth: int,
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
                    inner_content = todo.pop()
                    found += inner_content.images
                    todo += [form.content for form in inner_content.forms]
            except Exception:
                found = []
        tiles[key] = found
    if not tiles[key]:
        return []
    try:
        pattern_matrix = mult(_matrix(pattern.get("/Matrix")), base)
        xstep, ystep = abs(_num(pattern.get("/XStep"))), abs(_num(pattern.get("/YStep")))
    except (TypeError, ValueError):
        return []
    tile_positions = [(0, 0)]
    back = _inverse(pattern_matrix)
    if back is not None and xstep and ystep:
        inside = [apply(back, x, y) for x, y in points]
        x0, x1 = min(p[0] for p in inside), max(p[0] for p in inside)
        y0, y1 = min(p[1] for p in inside), max(p[1] for p in inside)
        eps = 1e-6
        if x1 - x0 <= xstep + eps and y1 - y0 <= ystep + eps:
            tile_positions = [(i, j)
                     for i in range(math.floor((x0 + eps) / xstep), max(math.ceil((x1 - eps) / xstep),
                                                                         math.floor((x0 + eps) / xstep) + 1))
                     for j in range(math.floor((y0 + eps) / ystep), max(math.ceil((y1 - eps) / ystep),
                                                                         math.floor((y0 + eps) / ystep) + 1))]
    return [Use(instruction_index, use.name, use.obj,
                mult(mult(use.ctm, (1.0, 0.0, 0.0, 1.0, i * xstep, j * ystep)), pattern_matrix))
            for i, j in tile_positions for use in tiles[key]]


def _stretch(m: Matrix) -> float:
    """The most a matrix lengthens anything (its larger singular value)."""
    a, b, c, d = m[:4]
    t, det = a * a + b * b + c * c + d * d, a * d - b * c
    return ((t + max(t * t - 4.0 * det * det, 0.0) ** 0.5) / 2.0) ** 0.5


def _draws_text_or_image(mask) -> bool:
    """True for a soft mask of the graphics state whose form draws text, an image or
    another form: it shows on the page as a shape, and this walk does not
    enter it."""
    try:
        form = mask.get("/G") if isinstance(mask, pikepdf.Dictionary) else None
        return form is not None and any(str(i.operator) in TEXT_SHOW + ("Do", "INLINE IMAGE")
                                        for i in pikepdf.parse_content_stream(form))
    except Exception:
        return True


def _pattern_with_text(resources) -> bool:
    """A tiling pattern in these resources that draws text or an image: it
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
