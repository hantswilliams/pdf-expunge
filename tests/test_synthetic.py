"""One small made-up
PDF per hard case, each through the whole round of
`pdf_expunge.flatten.redact_pages` (remove, save, the four checks of
`pdf_expunge.verify`, the fallback). A page the redactor can handle must
pass every check and keep its text; a page it cannot must be flattened, with
the reason. Either way, what went is in no stream of the saved file.

Text is 10 pt Helvetica at x 100, y 700 unless said: "World" in "Hello
World" is 125.56 to 151.67. Boxes are placed from the glyphs' own cells
(`box_over`), so they mean exactly the glyphs named.
"""
from __future__ import annotations

import io
import struct

import numpy as np
import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name
from PIL import Image
from test_content import identity_h
from test_remove import form_with
from test_verify import HELLO, WORLD, box_over, drawn, glyphs, link_over, pdf_of, text

from pdf_expunge.flatten import redact_pages
from pdf_expunge.remove import under

DRAW = b"q 200 0 0 100 50 60 cm /Im1 Do Q"          # the image from x 50 to 250, y 60 to 160
TOP_RIGHT = (150, 110, 250, 160)                     # a quarter of it, on whole samples of a 4 x 4 or 32 x 32 image
KEEP_OPEN: list = []


class Round:
    """`redact_pages` on a made-up file."""

    def __init__(self, data: bytes, boxes: dict, words: dict | None = None, **kw):
        self.before = data
        self.data, self.pages = redact_pages(data, boxes, words=words, **kw)

    def ok(self, page: int = 0) -> Round:
        """The page kept its text and passed every check."""
        r = self.pages[page]
        assert r.reasons == [] and not r.flattened and not r.removal.cannot
        return self

    def flat(self, page: int = 0, *why: str) -> Round:
        """The page was flattened, for these reasons, and holds no text."""
        r = self.pages[page]
        assert r.flattened and r.reasons == list(why)
        assert text(self.data, page) == "" and not glyphs(self.data, page)
        return self

    def everything(self) -> bytes:
        """Every object of the saved file, written out plain, and every stream decoded."""
        pdf = pikepdf.open(io.BytesIO(self.data))
        buf = io.BytesIO()
        pdf.save(buf, qdf=True, object_stream_mode=pikepdf.ObjectStreamMode.disable)
        streams = []
        for obj in pdf.objects:
            if isinstance(obj, pikepdf.Stream):
                try:
                    streams.append(obj.read_bytes())
                except pikepdf.PdfError:
                    streams.append(obj.read_raw_bytes())
        return buf.getvalue() + b"".join(streams)

    def absent(self, *what: bytes) -> Round:
        every = self.everything()
        for w in what:
            assert w not in every
        return self


def places(data: bytes, page: int = 0) -> list[tuple]:
    return [(g.cid, round(g.origin[0], 3), round(g.origin[1], 3)) for g in glyphs(data, page)]


def survivors(data: bytes, boxes, page: int = 0) -> list[tuple]:
    """Where every glyph not under a box was drawn: where it must still be."""
    return [p for g, p in zip(glyphs(data, page), places(data, page)) if not under(g, boxes)]


# --- text ------------------------------------------------------------------------------------------

def test_two_boxes_on_one_line_of_one_operator():
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td (Hello World Hello World) Tj ET")
    r = Round(data, {0: [box_over(data, 0, 5), box_over(data, 12, 17)]}, words={0: ["Hello"]}).ok()
    assert text(r.data).split() == ["World", "World"] and r.pages[0].removal.glyphs == 10
    r.absent(b"Hello")


def test_uneven_kerning_survivors_keep_their_exact_places():
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td [(Hel) -120 (lo) 300 ( Wor) -55.5 (ld)] TJ (after) Tj ET")
    box = box_over(data, 3, 5)                                           # "lo", and the space the 300 pulls under it
    r = Round(data, {0: [box]}).ok()
    assert places(r.data) == survivors(data, [box]) and r.pages[0].removal.glyphs == 3


def test_an_untouched_line_with_kerning_is_written_back_byte_for_byte():
    line = b"BT /F1 10 Tf 100 650 Td [(Un) -33.3 (touched) 120.25 (line)] TJ ET"
    data = pdf_of(HELLO + b" " + line)
    r = Round(data, {0: [WORLD]}).ok()

    def second_line(d: bytes) -> list[bytes]:
        pdf = pikepdf.open(io.BytesIO(d))
        ins = pikepdf.parse_content_stream(pdf.pages[0])
        start = [k for k, i in enumerate(ins) if str(i.operator) == "BT"][1]
        return [pikepdf.unparse_content_stream([i]) for i in ins[start:]]
    assert second_line(r.data) == second_line(data)


@pytest.mark.parametrize("state", [b"1.5 Tc", b"3 Tw", b"80 Tz", b"-0.7 Tc 4.5 Tw 135 Tz 2 Ts"])
def test_character_and_word_spacing_and_scaling(state):
    data = pdf_of(b"BT /F1 10 Tf " + state + b" 100 700 Td (Hello World Hello) Tj ( more) Tj ET")
    box = box_over(data, 6, 11)
    r = Round(data, {0: [box]}, words={0: ["World"]}).ok()
    assert places(r.data) == survivors(data, [box])
    r.absent(b"World")


def test_the_quote_operators():
    data = pdf_of(b"BT /F1 10 Tf 14 TL 100 714 Td (Hello World) ' 2 1 (Hello World) \" (last) ' ET")
    boxes = [box_over(data, 6, 11)]                                      # "World" on the ' line
    r = Round(data, {0: boxes}).ok()
    assert places(r.data) == survivors(data, boxes)
    assert text(r.data).split() == ["Hello", "Hello", "World", "last"]


def test_a_double_quote_that_loses_a_glyph_is_flattened_for_pdfminers_sake():
    """pdfminer does not move to the next line at a \" (the PDF specification
    does, and PDFium). Rewritten, the line is a T* and a TJ, which pdfminer
    reads at its right place, a line lower than it read it before, so check
    (d) sees ten characters move. Nothing drawn has moved; the page is
    flattened all the same."""
    data = pdf_of(b"BT /F1 10 Tf 14 TL 100 714 Td (Hello World) ' 2 1 (Hello World) \" (last) ' ET")
    r = Round(data, {0: [box_over(data, 17, 22)]})                            # "World" on the \" line
    r.flat(0, "(d) pdfminer reads 10 character(s) more than 2 pt from where they were")


def test_a_ligature_partly_under_a_box_goes_whole():
    def build(pdf, resources):
        resources["/Font"]["/F3"] = pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica,
            Encoding=Dictionary(Type=Name.Encoding, BaseEncoding=Name.WinAnsiEncoding,
                                Differences=Array([1, Name("/fi")]))))
    data = pdf_of(b"BT /F3 10 Tf 100 700 Td (a \001nd) Tj ET", build=build)        # "a find", fi one glyph
    fi = glyphs(data)[2].bbox
    r = Round(data, {0: [(fi[0] + 0.7 * (fi[2] - fi[0]), fi[1], fi[2], fi[3])]}).ok()  # its last 30 per cent
    assert r.pages[0].removal.glyphs == 1
    after = text(r.data)
    assert "nd" in after and "fi" not in after and "ﬁ" not in after


def made_truetype() -> bytes:
    """A TrueType font of our own, the glyphs of "Hello World" drawn as boxes."""
    fb = pytest.importorskip("fontTools.fontBuilder")
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    names = {" ": "space", "H": "H", "e": "e", "l": "l", "o": "o", "W": "W", "r": "r", "d": "d"}
    order = [".notdef", *names.values()]
    font = fb.FontBuilder(1000, isTTF=True)
    font.setupGlyphOrder(order)
    font.setupCharacterMap({ord(c): n for c, n in names.items()})
    shapes = {}
    for n in order:
        pen = TTGlyphPen(None)
        if n != "space":
            pen.moveTo((50, 0))
            pen.lineTo((50, 700))
            pen.lineTo((450, 700))
            pen.lineTo((450, 0))
            pen.closePath()
        shapes[n] = pen.glyph()
    font.setupGlyf(shapes)
    font.setupHorizontalMetrics({n: (250 if n == "space" else 500, 50) for n in order})
    font.setupHorizontalHeader(ascent=800, descent=-200)
    font.setupNameTable({"familyName": "Made", "styleName": "Regular"})
    font.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    font.setupPost()
    buf = io.BytesIO()
    font.save(buf)
    return buf.getvalue()


def test_a_subset_truetype_font_with_no_tounicode():
    program = made_truetype()

    def build(pdf, resources):
        widths = [250 if c == 32 else 500 if chr(c) in "HeloWrd" else 0 for c in range(32, 115)]
        descriptor = Dictionary(Type=Name.FontDescriptor, FontName=Name("/ABCDEF+Made"), Flags=32,
                                FontBBox=Array([0, -200, 500, 800]), ItalicAngle=0, Ascent=800, Descent=-200,
                                CapHeight=700, StemV=80, FontFile2=pdf.make_stream(program))
        resources["/Font"]["/F3"] = pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.TrueType, BaseFont=Name("/ABCDEF+Made"), FirstChar=32, LastChar=114,
            Widths=Array(widths), Encoding=Name.WinAnsiEncoding, FontDescriptor=descriptor))
    data = pdf_of(b"BT /F3 10 Tf 100 700 Td (Hello World) Tj ET", build=build)
    r = Round(data, {0: [box_over(data, 6, 11)]}, words={0: ["World"]}).ok()
    assert text(r.data) == "Hello"
    r.absent(b"World")


def test_a_two_byte_identity_h_font():
    data = pdf_of(b"BT /F2 10 Tf 100 700 Td <0003000400030004> Tj ET")
    r = Round(data, {0: [box_over(data, 1, 2)]}).ok()
    assert [c for c, *_ in places(r.data)] == [3, 3, 4]
    r.absent(b"\x00\x03\x00\x04\x00\x03\x00\x04")


def glyphless(pdf):
    """Tesseract's invisible OCR font: Type0, Identity-H, every code 500 wide,
    a code's Unicode value its own number."""
    to_unicode = pdf.make_stream(
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /Made def "
        b"1 begincodespacerange <0000> <FFFF> endcodespacerange "
        b"1 beginbfrange <0000> <FFFF> <0000> endbfrange endcmap "
        b"CMapName currentdict /CMap defineresource pop end end")
    descriptor = Dictionary(Type=Name.FontDescriptor, FontName=Name("/GlyphLessFont"), Flags=5,
                            FontBBox=Array([0, 0, 500, 1000]), ItalicAngle=0, Ascent=1000, Descent=0,
                            CapHeight=1000, StemV=80)
    descendant = pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name("/GlyphLessFont"), DW=500,
        CIDToGIDMap=Name.Identity, FontDescriptor=descriptor,
        CIDSystemInfo=Dictionary(Registry=pikepdf.String("Adobe"), Ordering=pikepdf.String("Identity"), Supplement=0)))
    return pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type0, BaseFont=Name("/GlyphLessFont"),
                                        Encoding=Name("/Identity-H"), DescendantFonts=Array([descendant]),
                                        ToUnicode=to_unicode))


def test_tesseracts_invisible_text_over_a_scan():
    scan = np.full((198, 153), 255, dtype=np.uint8)              # 612 x 792 at a quarter: a sample is 4 pt
    scan[21:23, 25:32] = 0                                       # "Hello", x 100 to 128, y 700 to 708
    scan[21:23, 35:41] = 0                                       # "World", x 140 to 164

    def build(pdf, resources):
        resources["/Font"]["/F4"] = glyphless(pdf)
        resources["/XObject"] = Dictionary(Scan=pdf.make_stream(
            scan.tobytes(), Type=Name.XObject, Subtype=Name.Image, Width=153, Height=198, BitsPerComponent=8,
            ColorSpace=Name.DeviceGray))
    content = (b"q 612 0 0 792 0 0 cm /Scan Do Q BT 3 Tr /F4 10 Tf 1 0 0 1 100 700 Tm 112 Tz "
               b"<00480065006C006C006F> Tj 1 0 0 1 140 700 Tm 96 Tz <0057006F0072006C0064> Tj ET")
    data = pdf_of(content, build=build)
    assert text(data).split() == ["Hello", "World"]
    r = Round(data, {0: [box_over(data, 5, 10)]}, words={0: ["World"]}).ok()
    assert text(r.data) == "Hello" and r.pages[0].removal.images == 1
    px = drawn(r.data)
    assert (px[84:92, 140:164] > 250).all() and (px[84:92, 100:128] < 5).all()   # the scan's "World" is paper now
    r.absent(scan.tobytes())


# --- forms -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("content, matrix, first", [
    (HELLO, (1, 0, 0, 1, 0, 0), 6),                                      # text in a form
    (b"BT /F1 10 Tf 100 100 Td (Hello World) Tj ET", (0, 1, -1, 0, 612, 0), 6),     # turned a quarter
    (b"BT /F1 10 Tf 100 300 Td (Hello World) Tj ET", (2, 0, 0, 2, -50, 0), 6),      # twice the size
    (b"BT /F1 10 Tf 100 300 Td (Hello World) Tj ET", (0.5, 0.3, -0.3, 0.5, 200, 200), 6),   # turned and shrunk
])
def test_text_in_a_form(content, matrix, first):
    data = pdf_of(b"/Fm1 Do", build=form_with(content, matrix))
    box = box_over(data, first, first + 5)
    r = Round(data, {0: [box]}, words={0: ["World"]}).ok()
    assert places(r.data) == survivors(data, [box])
    r.absent(b"World")


def test_a_form_inside_a_form_that_the_page_also_lists():
    def build(pdf, resources):
        form_with(HELLO)(pdf, resources)
        outer = pdf.make_stream(b"q 1 0 0 1 20 -50 cm /Fm1 Do Q", Type=Name.XObject, Subtype=Name.Form,
                                BBox=Array([0, 0, 612, 792]))
        outer["/Resources"] = Dictionary(XObject=Dictionary(Fm1=resources["/XObject"]["/Fm1"]))
        resources["/XObject"]["/Outer"] = outer
    data = pdf_of(b"/Outer Do", build=build)
    r = Round(data, {0: [box_over(data, 6, 11)]}, words={0: ["World"]}).ok()
    assert text(r.data) == "Hello"
    r.absent(b"World")


def test_one_form_placed_twice_with_a_box_on_one_placement():
    data = pdf_of(b"/Fm1 Do q 1 0 0 1 0 -100 cm /Fm1 Do Q", build=form_with(HELLO))
    r = Round(data, {0: [WORLD]}).ok()
    assert text(r.data).split() == ["Hello", "Hello", "World"]


def test_one_form_on_two_pages_with_a_box_on_one_page():
    data = pdf_of(b"/Fm1 Do", b"/Fm1 Do", build=form_with(HELLO))
    r = Round(data, {0: [WORLD]}, words={0: ["World"]}).ok()
    assert (text(r.data, 0), text(r.data, 1)) == ("Hello", "Hello World")
    assert 1 not in r.pages


# --- pages -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("keys", [
    lambda pdf, pages: pages[0].obj.__setitem__("/Rotate", 90),
    lambda pdf, pages: pdf.Root.Pages.__setitem__("/Rotate", 270),
    lambda pdf, pages: pages[0].obj.__setitem__("/CropBox", Array([50, 100, 562, 742])),
    lambda pdf, pages: (pages[0].obj.__setitem__("/MediaBox", Array([-30, -40, 582, 752])),
                        pages[0].obj.__setitem__("/Rotate", 180)),
])
def test_a_turned_page_and_one_that_does_not_start_at_nought(keys):
    data = pdf_of(HELLO + b" BT /F1 10 Tf 100 650 Td (Another line) Tj ET", keys=keys)
    r = Round(data, {0: [WORLD]}, words={0: ["World"]}).ok()
    assert places(r.data) == survivors(data, [WORLD])
    r.absent(b"World")


# --- images ----------------------------------------------------------------------------------------

NOISE = np.random.default_rng(1).integers(0, 230, size=(32, 32, 3), dtype=np.uint8)    # no sample is paper
GREY2 = np.random.default_rng(2).integers(0, 256, size=256, dtype=np.uint8).tobytes()     # 32 x 32, two bits
INDICES = np.random.default_rng(3).integers(0, 3, size=32 * 32, dtype=np.uint8).tobytes()
MASK = np.random.default_rng(4).integers(60, 255, size=32 * 32, dtype=np.uint8).tobytes()
SMALL_MASK = np.random.default_rng(5).integers(60, 255, size=8 * 8, dtype=np.uint8).tobytes()
BITS = np.random.default_rng(6).random((32, 32)) < 0.4


def image(pdf, data: bytes, *, w: int = 32, h: int = 32, bpc: int = 8, **keys):
    return pdf.make_stream(data, Type=Name.XObject, Subtype=Name.Image, Width=w, Height=h, BitsPerComponent=bpc,
                           **keys)


def with_image(make, *contents: bytes, keys=None) -> bytes:
    def build(pdf, resources):
        resources["/XObject"] = Dictionary(Im1=make(pdf))
    return pdf_of(*(contents or (DRAW,)), build=build, keys=keys)


def encoded(px: np.ndarray, fmt: str, **kw) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(px).save(buf, fmt, **kw)
    return buf.getvalue()


def cmyk_jpeg() -> bytes:
    buf = io.BytesIO()
    Image.frombytes("CMYK", (32, 32), np.dstack([NOISE, NOISE[:, :, :1] // 2]).tobytes()).save(buf, "JPEG", quality=95)
    return buf.getvalue()


def g4(bits: np.ndarray) -> bytes:
    """CCITT group 4 for a one-bit picture (True is black), as a TIFF strip holds it."""
    buf = io.BytesIO()
    Image.fromarray(np.where(bits, 255, 0).astype(np.uint8)).convert("1").save(buf, "TIFF", compression="group4")
    tif = Image.open(io.BytesIO(buf.getvalue()))
    start, length = tif.tag_v2[273][0], tif.tag_v2[279][0]
    return buf.getvalue()[start:start + length]


def jbig2(bits: np.ndarray) -> bytes:
    """A JBIG2 stream as PDF embeds one: page information, one generic region
    coded with MMR (group 4), end of page."""
    h, w = bits.shape

    def segment(number: int, kind: int, data: bytes) -> bytes:
        return struct.pack(">IBBBI", number, kind, 0, 1, len(data)) + data
    region = struct.pack(">IIIIB", w, h, 0, 0, 0) + bytes([1]) + g4(bits)
    return segment(0, 48, struct.pack(">IIIIBH", w, h, 0, 0, 0, 0)) + segment(1, 38, region) + segment(2, 49, b"")


IMAGES = {
    "RGB": lambda pdf: image(pdf, NOISE.tobytes(), ColorSpace=Name.DeviceRGB),
    "grey, two bits": lambda pdf: image(pdf, GREY2, bpc=2, ColorSpace=Name.DeviceGray),
    "16 bits": lambda pdf: image(pdf, (NOISE.astype(">u2") * 257).tobytes(), bpc=16, ColorSpace=Name.DeviceRGB),
    "indexed": lambda pdf: image(pdf, INDICES,
                                 ColorSpace=Array([Name.Indexed, Name.DeviceRGB, 3,
                                                   pikepdf.String(bytes([200, 0, 0, 0, 200, 0, 0, 0, 200, 255, 255, 255]))])),
    "JPEG": lambda pdf: image(pdf, encoded(NOISE, "JPEG", quality=95), ColorSpace=Name.DeviceRGB,
                              Filter=Name.DCTDecode),
    "grey JPEG": lambda pdf: image(pdf, encoded(NOISE[:, :, 0], "JPEG", quality=95), ColorSpace=Name.DeviceGray,
                                   Filter=Name.DCTDecode),
    "CMYK JPEG": lambda pdf: image(pdf, cmyk_jpeg(),
                                   ColorSpace=Name.DeviceCMYK, Filter=Name.DCTDecode),
    "JPEG 2000": lambda pdf: image(pdf, encoded(NOISE, "JPEG2000", irreversible=False), Filter=Name.JPXDecode),
    "CCITT": lambda pdf: image(pdf, g4(BITS), bpc=1, ColorSpace=Name.DeviceGray, Filter=Name.CCITTFaxDecode,
                               DecodeParms=Dictionary(K=-1, Columns=32, Rows=32)),
    "JBIG2": lambda pdf: image(pdf, jbig2(BITS), bpc=1, ColorSpace=Name.DeviceGray, Filter=Name.JBIG2Decode),
    "soft mask": lambda pdf: image(pdf, NOISE.tobytes(), ColorSpace=Name.DeviceRGB, SMask=image(
        pdf, MASK, ColorSpace=Name.DeviceGray)),
    "soft mask of another size": lambda pdf: image(pdf, NOISE.tobytes(), ColorSpace=Name.DeviceRGB, SMask=image(
        pdf, SMALL_MASK, w=8, h=8, ColorSpace=Name.DeviceGray)),
}


@pytest.mark.parametrize("kind", list(IMAGES))
def test_a_quarter_of_an_image_under_a_box(kind):
    data = with_image(IMAGES[kind])
    r = Round(data, {0: [TOP_RIGHT]}).ok()
    assert (r.pages[0].removal.images, r.pages[0].removal.images_out) == (1, 0)
    pdf = pikepdf.open(io.BytesIO(data))
    old = pdf.pages[0].obj.Resources.XObject.Im1.read_raw_bytes()
    r.absent(old)


def test_an_image_inside_a_form():
    def make(pdf):
        form = pdf.make_stream(DRAW, Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 612, 792]))
        form["/Resources"] = Dictionary(XObject=Dictionary(Im1=IMAGES["RGB"](pdf)))
        return form
    r = Round(with_image(make, b"/Im1 Do"), {0: [TOP_RIGHT]}).ok()
    assert (r.pages[0].removal.images, r.pages[0].removal.forms) == (1, 1)
    r.absent(NOISE.tobytes())


def test_an_image_shared_by_two_pages_keeps_its_samples_on_the_other():
    r = Round(with_image(IMAGES["RGB"], DRAW, DRAW), {0: [TOP_RIGHT]}).ok()
    assert NOISE.tobytes() in r.everything()                     # page 2 still draws it
    pdf = pikepdf.open(io.BytesIO(r.data))
    assert pdf.pages[1].obj.Resources.XObject.Im1.read_bytes() == NOISE.tobytes()


def test_an_image_turned_a_quarter():
    data = with_image(IMAGES["RGB"], b"q 0 200 -100 0 300 100 cm /Im1 Do Q")     # x 200 to 300, y 100 to 300
    r = Round(data, {0: [(250, 200, 300, 300)]}).ok()
    assert r.pages[0].removal.images == 1


def test_an_image_the_box_covers_is_taken_out_and_no_longer_in_the_file():
    r = Round(with_image(IMAGES["RGB"]), {0: [(40, 50, 260, 170)]}).ok()
    assert (r.pages[0].removal.images, r.pages[0].removal.images_out) == (0, 1)
    r.absent(NOISE.tobytes())
    pdf = pikepdf.open(io.BytesIO(r.data))
    assert "/Im1" not in pdf.pages[0].obj.Resources.get("/XObject", {})


INLINE = b"q 200 0 0 100 50 60 cm BI /W 2 /H 2 /CS /G /BPC 8 ID \x10\x20\x30\x40 EI Q"


def test_an_inline_image_wholly_under_a_box_goes():
    r = Round(pdf_of(INLINE + b" " + HELLO), {0: [(40, 50, 260, 170)]}).ok()
    assert r.pages[0].removal.images_out == 1 and text(r.data) == "Hello World"
    r.absent(b"\x10\x20\x30\x40")


def test_an_inline_image_partly_under_a_box_sends_the_page_to_the_fallback():
    """remove takes an inline image a box touches out whole; what it drew
    outside the box goes with it, which check (b) sees."""
    r = Round(pdf_of(INLINE + b" " + HELLO), {0: [TOP_RIGHT]})
    assert r.pages[0].removal.images_out == 1
    assert len(r.pages[0].reasons) == 1 and r.pages[0].reasons[0].startswith("(b)")
    r.flat(0, *r.pages[0].reasons).absent(b"\x10\x20\x30\x40")


def test_a_picture_behind_a_letter_is_taken_out_and_the_letter_stays():
    """A box for pictures alone: the image it touches goes whole, beyond the
    box too, and the text printed over it is neither removed nor moved."""
    data = with_image(IMAGES["RGB"], DRAW + b" BT /F1 10 Tf 60 100 Td (Hello World) Tj ET " + HELLO)
    box = box_over(data, 17, 22)                                         # the second "World", off the picture
    r = Round(data, {0: [box]}, words={0: ["nothing"]}, image_boxes={0: [(60, 70, 120, 120)]}).ok()
    assert r.pages[0].image_removal.images_out == 1 and r.pages[0].image_removal.images_were == [(50, 60, 250, 160)]
    assert text(r.data).split() == ["Hello", "Hello", "World"]
    assert (drawn(r.data)[792 - 160:792 - 110, 150:250] > 250).all()        # paper where the picture was
    r.absent(NOISE.tobytes())


def test_a_refused_page_with_a_picture_box_is_flattened_with_that_box_black_too():
    data = with_image(IMAGES["RGB"], DRAW + b" BT /F1 10 Tf 60 300 Td (Hello World) Tj 4 Tr (clip) Tj ET")
    r = Round(data, {0: [box_over(data, 11, 15)]}, image_boxes={0: [(60, 70, 120, 120)]})
    r.flat(0, "not removed: text used as a clipping shape")
    assert (drawn(r.data)[792 - 118:792 - 72, 62:118] < 5).all()


# --- drawings and annotations ----------------------------------------------------------------------

def test_a_clipping_path_under_a_box_is_untouched():
    data = pdf_of(b"q 90 690 80 30 re W n BT /F1 10 Tf 100 700 Td (Hello World) Tj ET Q")
    r = Round(data, {0: [(80, 680, 180, 730)]}).ok()
    pdf = pikepdf.open(io.BytesIO(r.data))
    ops = [str(i.operator) for i in pikepdf.parse_content_stream(pdf.pages[0])]
    assert ops[:4] == ["q", "re", "W", "n"] and r.pages[0].removal.drawings == 0


def test_a_stroke_whose_width_reaches_outside_the_box_stays():
    data = pdf_of(b"q 10 w 0 0 1 RG 100 300 m 200 300 l S Q " + HELLO)
    r = Round(data, {0: [(95, 297, 205, 303)]}).ok()
    assert r.pages[0].removal.drawings == 0 and not r.pages[0].removal.changed
    r = Round(data, {0: [(94, 294, 206, 306)]}).ok()
    assert r.pages[0].removal.drawings == 1


def test_a_link_over_a_removed_address_sends_the_page_to_the_fallback():
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td (Visit www.example.org/someone today) Tj ET",
                  keys=link_over((128, 696, 245, 708), "https://www.example.org/someone"))
    r = Round(data, {0: [box_over(data, 6, 29)]}, words={0: ["www.example.org/someone"]})
    r.flat(0, "(c) 1 annotation(s) touch a box").absent(b"someone")
    pdf = pikepdf.open(io.BytesIO(r.data))
    assert "/Annots" not in pdf.pages[0].obj


# --- what the redactor refuses: flattened from the original ---------------------------------------

def type3(pdf):
    """A Type3 font whose glyph draws a picture: one the layout cannot measure."""
    proc = pdf.make_stream(b"500 0 d0 q 500 0 0 500 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q")
    return pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.Type3, FontBBox=Array([0, 0, 500, 700]),
        FontMatrix=Array([0.001, 0, 0, 0.001, 0, 0]), CharProcs=Dictionary(a=proc),
        Encoding=Dictionary(Type=Name.Encoding, Differences=Array([97, Name("/a")])),
        FirstChar=97, LastChar=97, Widths=Array([500]), Resources=Dictionary()))


def identity_v(pdf):
    font = identity_h(pdf)
    font["/Encoding"] = Name("/Identity-V")
    return font


def pattern_with_text(pdf):
    return pdf.make_stream(b"BT /F1 10 Tf 0 0 Td (Hello) Tj ET", Type=Name.Pattern, PatternType=1, PaintType=1,
                           TilingType=1, BBox=Array([0, 0, 50, 20]), XStep=50, YStep=20,
                           Resources=Dictionary(Font=Dictionary(F1=pdf.make_indirect(Dictionary(
                               Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica)))))


def soft_mask(pdf, content: bytes, **resources):
    """A graphics state whose soft mask is a form drawing `content`."""
    form = pdf.make_stream(content, Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 612, 792]),
                           Group=Dictionary(S=Name.Transparency, CS=Name.DeviceGray), Resources=Dictionary(**resources))
    return Dictionary(GS1=Dictionary(Type=Name.ExtGState, SMask=Dictionary(Type=Name.Mask, S=Name.Luminosity, G=form)))


@pytest.mark.parametrize("content, build, why", [
    (b"q /GS1 gs 0 0 0 rg 90 690 300 60 re f Q",
     lambda pdf, res: res.__setitem__("/ExtGState", soft_mask(
         pdf, b"1 g BT /F1 40 Tf 100 700 Td (Hello) Tj ET", Font=res["/Font"])),
     "text or a picture inside a soft mask"),
    (b"q /GS1 gs 0 0 0 rg 90 690 300 60 re f Q",
     lambda pdf, res: res.__setitem__("/ExtGState", soft_mask(
         pdf, b"q 300 0 0 60 90 690 cm /Im1 Do Q", XObject=Dictionary(Im1=image(pdf, NOISE.tobytes(), ColorSpace=Name.DeviceRGB)))),
     "text or a picture inside a soft mask"),
    (b"BT /F5 10 Tf 100 700 Td (aaa) Tj ET " + HELLO.replace(b"700", b"650"),
     lambda pdf, res: res["/Font"].__setitem__("/F5", type3(pdf)), "Type3 font"),
    (b"BT /F6 10 Tf 100 700 Td <00030004> Tj ET",
     lambda pdf, res: res["/Font"].__setitem__("/F6", identity_v(pdf)), "vertical writing"),
    (b"BT /F1 10 Tf 100 700 Td 5 Tr (Hello World) Tj ET", None, "text used as a clipping shape"),
    (b"/Pattern cs /P1 scn 300 300 100 100 re f " + HELLO,
     lambda pdf, res: res.__setitem__("/Pattern", Dictionary(P1=pattern_with_text(pdf))),
     "text or a picture inside a pattern"),
])
def test_what_the_redactor_refuses_is_flattened_with_its_boxes_black(content, build, why):
    data = pdf_of(content, build=build)
    box = (95, 690, 175, 760)
    r = Round(data, {0: [box]}).flat(0, f"not removed: {why}")
    assert (drawn(r.data)[792 - 758:792 - 692, 97:173] < 16).all()


def test_a_soft_mask_that_only_draws_a_shape_is_no_reason_to_flatten():
    data = pdf_of(b"q /GS1 gs 0 0 0 rg 300 300 100 100 re f Q " + HELLO,
                  build=lambda pdf, res: res.__setitem__("/ExtGState", soft_mask(pdf, b"1 g 300 300 50 100 re f")))
    Round(data, {0: [WORLD]}, words={0: ["World"]}).ok().absent(b"World")


def test_a_page_burned_whole_with_tabs_in_a_row_keeps_no_text_and_is_not_flattened():
    """Tabs are codes the font gives no width; with the whole page boxed, where they stand does not matter."""
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td (Name:\t\t\t\t) Tj 0 -20 Td (Hello World) Tj ET")
    r = Round(data, {0: [(0, 0, 612, 792)]}, words={0: ["World"]}).ok()
    assert text(r.data) == "" and not glyphs(r.data)


def test_ink_after_such_tabs_goes_too_but_the_check_cannot_vouch_for_it():
    """PDFium reads what follows a code with no width a space further on than
    the layout draws it, so check (d) does not find the characters it read
    at any glyph that went. Removed all the same; the page is flattened."""
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td (Name:\t\t\t\t) Tj (Hello World) Tj ET")
    r = Round(data, {0: [(0, 0, 612, 792)]})
    assert not r.pages[0].removal.cannot and r.pages[0].removal.glyphs == 20
    r.flat(0, "(d) PDFium no longer reads 9 character(s) outside the boxes")


def test_a_page_whose_box_is_not_where_the_caller_places_it_is_burned_whole():
    """`page_boxes` is the whole page as the caller's conversion places
    it. Where that is not the page's visible box, the boxes cannot be
    trusted either: the page is burned whole, a black picture."""
    data = pdf_of(HELLO, HELLO, keys=lambda pdf, pages: pages[0].obj.__setitem__("/CropBox", Array([-20, -30, 700, 900])))
    there = {0: (0, 0, 612, 792), 1: (0, 0, 612, 792)}
    Round(data, {0: [WORLD], 1: [WORLD]}, whole_pages=there).ok(0).ok(1)
    r = Round(data, {0: [WORLD], 1: [WORLD]}, whole_pages={**there, 0: (-20, -30, 700, 900)})
    r.flat(0, "not removed: the boxes are not where the page is").ok(1)
    assert (drawn(r.data, 0) < 40).all()


def test_a_page_the_redactor_damaged_is_flattened_from_the_original(monkeypatch):
    """A redactor that also drops a line it should have kept: the checks see
    it, and the picture is of the page as it came in, the line still there."""
    from pdf_expunge import flatten
    real = flatten.remove

    def careless(pdf, page, boxes, fonts, **kw):
        done = real(pdf, page, boxes, fonts, **kw)
        page.obj["/Contents"] = pdf.make_stream(page.obj.Contents.read_bytes().replace(b"(Kept line)", b"()"))
        return done
    monkeypatch.setattr(flatten, "remove", careless)
    data = pdf_of(HELLO + b" BT /F1 10 Tf 100 600 Td (Kept line) Tj ET")
    r = Round(data, {0: [WORLD]})
    assert r.pages[0].flattened and {w[:3] for w in r.pages[0].reasons} == {"(b)", "(d)"}
    px = drawn(r.data)
    assert (px[792 - 608:792 - 598, 100:140] < 128).any()        # "Kept line", drawn from the original
    assert (px[792 - 712:792 - 695, 128:160] < 16).all()         # the box, black
    r.absent(b"World", b"Kept")
