"""pdf_expunge.content: where each glyph lands, on small made-up pages.

Helvetica's widths (in thousandths): H 722, e 556, l 222, o 556, space 278.
"""
from __future__ import annotations

import io

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name

from pdf_expunge.content import Fonts, layout

KEEP: list = []


def helvetica(pdf: pikepdf.Pdf):
    return pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica))


def identity_h(pdf: pikepdf.Pdf):
    """A Type0 font with two-byte codes: code 3 is 500 wide, code 4 is 600."""
    descendant = pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name("/AAAAAA+Made"),
        CIDSystemInfo=Dictionary(Registry=pikepdf.String("Adobe"), Ordering=pikepdf.String("Identity"), Supplement=0),
        DW=1000, W=Array([3, Array([500, 600])])))
    return pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type0, BaseFont=Name("/AAAAAA+Made"),
                                        Encoding=Name("/Identity-H"), DescendantFonts=Array([descendant])))


def page_of(content: bytes, *, build=None, own_resources: bool = True):
    """(page, fonts) for a one-page PDF drawing `content` with /F1 Helvetica
    and /F2 the two-byte font. `build(pdf, resources)` may add to them."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    resources = Dictionary(Font=Dictionary(F1=helvetica(pdf), F2=identity_h(pdf)))
    if build:
        build(pdf, resources)
    page = pdf.pages[0]
    page.obj["/Contents"] = pdf.make_stream(content)
    if own_resources:
        page.obj["/Resources"] = resources
    else:
        del page.obj["/Resources"]
        pdf.Root.Pages["/Resources"] = resources
    buf = io.BytesIO()
    pdf.save(buf)
    data = buf.getvalue()
    again = pikepdf.open(io.BytesIO(data))
    KEEP.append(again)           # a page does not keep its document open
    return again.pages[0], Fonts(data)


def origins(content) -> list[tuple[float, float]]:
    return [(round(g.origin[0], 3), round(g.origin[1], 3)) for g in content.all_glyphs()]


def test_tj_places_each_code_by_the_fonts_widths():
    c = layout(*page_of(b"BT /F1 10 Tf 100 700 Td (Hello) Tj ET"))
    assert origins(c) == [(100, 700), (107.22, 700), (112.78, 700), (115.0, 700), (117.22, 700)]
    g = c.glyphs[1]
    assert (g.instruction_index, g.item, g.start, g.end, g.cid) == (3, 0, 1, 2, ord("e"))
    assert g.advance == pytest.approx(556)
    x0, y0, x1, y1 = g.bbox
    assert (x0, x1) == pytest.approx((107.22, 112.78))
    assert y1 - y0 == pytest.approx(10) and y0 < 700 < y1      # descent below the line, one font size tall
    assert not c.all_unsupported()


def test_tj_array_numbers_move_the_line_back_by_thousandths():
    c = layout(*page_of(b"BT /F1 10 Tf 100 700 Td [(H) -500 (e) 1000 (l)] TJ ET"))
    assert origins(c) == [(100, 700), (112.22, 700), (107.78, 700)]
    assert [g.item for g in c.glyphs] == [0, 2, 4]


def test_character_and_word_spacing_and_horizontal_scaling():
    c = layout(*page_of(b"BT /F1 10 Tf 1 Tc 2 Tw 50 Tz 100 700 Td (H e) Tj ET"))
    # H: (7.22 + 1) / 2; the space: (2.78 + 1 + 2) / 2
    assert origins(c) == [(100, 700), (104.11, 700), (107.0, 700)]
    assert [round(g.advance, 3) for g in c.glyphs] == [822, 578, 656]
    assert c.glyphs[0].bbox[2] - c.glyphs[0].bbox[0] == pytest.approx(3.61)     # the cell is the glyph, not the spacing


def test_next_line_operators():
    c = layout(*page_of(b"BT /F1 10 Tf 12 TL 100 700 Td (H) Tj T* (H) Tj (H) ' 1 2 (H e) \" 0 -20 TD (H) Tj T* (H) Tj ET"))
    ys = [y for _, y in origins(c)]
    assert ys == [700, 688, 676, 664, 664, 664, 644, 624]
    xs = [x for x, _ in origins(c)]
    assert xs[3:6] == [100, 109.22, 115.0]          # " set word spacing 1 and character spacing 2


def test_text_rise_and_the_graphics_stack():
    c = layout(*page_of(b"q 2 0 0 2 10 20 cm BT /F1 10 Tf 5 Ts 100 300 Td (H) Tj ET Q BT /F1 10 Tf 100 300 Td (H) Tj ET"))
    assert origins(c) == [(210, 630), (100, 300)]
    assert c.glyphs[0].bbox[2] - c.glyphs[0].bbox[0] == pytest.approx(14.44)


def test_two_byte_codes_of_an_identity_h_font():
    c = layout(*page_of(b"BT /F2 10 Tf 3 Tw 100 700 Td <000300040003> Tj ET"))
    assert origins(c) == [(100, 700), (105, 700), (111, 700)]
    assert [(g.start, g.end, g.cid) for g in c.glyphs] == [(0, 2, 3), (2, 4, 4), (4, 6, 3)]
    assert [g.advance for g in c.glyphs] == [500, 600, 500]      # word spacing is for one-byte spaces only


def test_a_form_is_entered_where_it_is_drawn_with_its_own_matrix_and_fonts():
    def build(pdf, resources):
        form = pdf.make_stream(b"BT /Fx 10 Tf 0 0 Td (e) Tj ET")
        form["/Type"], form["/Subtype"], form["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 100, 100])
        form["/Matrix"] = Array([1, 0, 0, 1, 50, 60])
        form["/Resources"] = Dictionary(Font=Dictionary(Fx=helvetica(pdf)))
        resources["/XObject"] = Dictionary(Fm1=form)

    c = layout(*page_of(b"BT /F1 10 Tf 100 700 Td (H) Tj ET q 1 0 0 1 10 0 cm /Fm1 Do Q BT /F1 10 Tf 100 600 Td (l) Tj ET",
                        build=build))
    assert origins(c) == [(100, 700), (60, 60), (100, 600)]
    assert [g.cid for g in c.all_glyphs()] == [ord("H"), ord("e"), ord("l")]
    assert len(c.glyphs) == 2 and len(c.forms) == 1 and c.forms[0].name == "/Fm1"


def test_resources_on_the_page_tree_are_found():
    c = layout(*page_of(b"BT /F1 10 Tf 100 700 Td (H) Tj ET", own_resources=False))
    assert origins(c) == [(100, 700)]


def test_an_image_is_recorded_with_where_it_is_drawn():
    def build(pdf, resources):
        image = pdf.make_stream(b"\x00", Type=Name.XObject, Subtype=Name.Image, Width=1, Height=1,
                                ColorSpace=Name.DeviceGray, BitsPerComponent=8)
        resources["/XObject"] = Dictionary(Im1=image)

    c = layout(*page_of(b"q 200 0 0 100 50 60 cm /Im1 Do Q", build=build))
    assert [(u.name, u.ctm) for u in c.images] == [("/Im1", (200, 0, 0, 100, 50, 60))]


@pytest.mark.parametrize("content, why", [
    (b"BT /F3 10 Tf (H) Tj ET", "Type3 font"),
    (b"BT /Nope 10 Tf (H) Tj ET", "font not readable"),
    (b"BT (H) Tj ET", "no font set"),
])
def test_text_it_cannot_measure_is_named_not_guessed(content, why):
    def build(pdf, resources):
        # a glyph that draws a picture: its ink cannot be measured
        glyph = pdf.make_stream(b"500 0 d0 q 500 0 0 500 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q")
        resources["/Font"]["/F3"] = pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.Type3, FontBBox=Array([0, 0, 1000, 1000]),
            FontMatrix=Array([0.001, 0, 0, 0.001, 0, 0]), CharProcs=Dictionary(a=glyph),
            Encoding=Dictionary(Type=Name.Encoding, Differences=Array([72, Name("/a")])),
            FirstChar=72, LastChar=72, Widths=Array([500])))

    c = layout(*page_of(content, build=build))
    assert c.all_unsupported() == [why] and not c.glyphs


def test_a_form_that_draws_itself_stops():
    def build(pdf, resources):
        form = pdf.make_stream(b"/Fm1 Do")
        form["/Type"], form["/Subtype"], form["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 10, 10])
        resources["/XObject"] = Dictionary(Fm1=form)

    c = layout(*page_of(b"/Fm1 Do", build=build))
    assert c.all_unsupported() == ["form nested too deep or inside itself"]
