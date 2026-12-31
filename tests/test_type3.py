"""Type3 text measured and removed.

The made-up font is shaped like those some programs write: no
/ToUnicode, a font box far from the glyphs, a `d1` box far larger than any
glyph, and procedures that move their own drawing. At 10 pt a unit of glyph
space is a tenth of a point: "a" paints 5 pt wide and 7 high from half a
point after its origin, "b" reaches 2 pt under the baseline, and code "s"
is the space: it paints nothing.
"""
from __future__ import annotations

import io

import numpy as np
import pikepdf
import pypdfium2 as pdfium
import pytest
from pikepdf import Array, Dictionary, Name
from test_synthetic import DRAW, IMAGES, NOISE, Round
from test_verify import HELLO, pdf_of, removed, saved

from pdf_expunge import verify
from pdf_expunge.content import Fonts, layout
from pdf_expunge.remove import remove, under
from pdf_expunge.verify import check_pages

D1 = b"60 0 -1000 -1000 1000 1000 d1 "
PROCS = {
    "a": D1 + b"q 1 0 0 1 0 -900 cm 5 900 50 70 re f Q",
    "b": D1 + b"q 1 0 0 1 300 0 cm -295 -20 50 90 re f Q",
    "space": b"30 0 -1000 -1000 1000 1000 d1",
}
LINE = b"BT /F3 10 Tf 100 700 Td (aabsab) Tj ET"          # origins at 100, 106, 112, 118 (the space), 121, 127


def type3(pdf, *, matrix=(0.01, 0, 0, 0.01, 0, 0), procs=PROCS, **more):
    return pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.Type3, FontBBox=Array([0, -11400, 600, -11300]), FontMatrix=Array(list(matrix)),
        CharProcs=Dictionary(**{k: pdf.make_stream(v) for k, v in procs.items()}),
        Encoding=Dictionary(Type=Name.Encoding, Differences=Array([97, Name.a, Name.b, 115, Name.space])),
        FirstChar=97, LastChar=115, Widths=Array([60, 60] + [0] * 16 + [30]), Resources=Dictionary(), **more))


def page(content: bytes = LINE, **font) -> bytes:
    return pdf_of(content, build=lambda pdf, res: res["/Font"].__setitem__("/F3", type3(pdf, **font)))


def cells(data: bytes):
    pdf = pikepdf.open(io.BytesIO(data))
    return layout(pdf.pages[0], Fonts(data))


def ink(data: bytes) -> tuple[float, float, float, float]:
    """Where PDFium paints the page dark, in PDF user space, to a quarter point."""
    px = pdfium.PdfDocument(data)[0].render(scale=4, grayscale=True).to_numpy()
    px = px[..., 0] if px.ndim == 3 else px
    ys, xs = np.nonzero(px < 128)
    return xs.min() / 4, 792 - (ys.max() + 1) / 4, (xs.max() + 1) / 4, 792 - ys.min() / 4


def close(a, b, tol=0.3) -> bool:
    return max(abs(x - y) for x, y in zip(a, b)) <= tol


# --- the layout ------------------------------------------------------------------------------------

def test_a_type3_glyphs_cell_is_its_ink_not_the_fonts_box_nor_d1():
    c = cells(page())
    assert c.all_unsupported() == []
    a, _, b, s = c.glyphs[:4]
    assert close(a.bbox, (100.5, 700, 105.5, 707), 0.001) and close(b.bbox, (112.5, 698, 117.5, 707), 0.001)
    assert not a.blank and s.blank
    # a space: its advance, from the font's lowest ink to its tallest; so is every glyph's line cell
    assert close(s.bbox, (118, 698, 121, 707), 0.001) and close(_box(a.line), (100, 698, 106, 707), 0.001)
    # pdfminer's box for the character is the font's, far from the glyph
    assert a.plumber[3] < 600
    assert [round(g.origin[0], 3) for g in c.glyphs] == [100, 106, 112, 118, 121, 127]


def _box(quad):
    xs, ys = [p[0] for p in quad], [p[1] for p in quad]
    return min(xs), min(ys), max(xs), max(ys)


@pytest.mark.parametrize("case, content, font", [
    ("as is", b"BT /F3 10 Tf 100 700 Td (a) Tj ET", {}),
    ("a descender", b"BT /F3 10 Tf 100 700 Td (b) Tj ET", {}),
    ("scaled, with a rise", b"BT /F3 10 Tf 150 Tz 4 Ts 100 700 Td (a) Tj ET", {}),
    ("a turned line", b"BT /F3 10 Tf 0 1 -1 0 300 300 Tm (b) Tj ET", {}),
    ("a font matrix that flips", b"BT /F3 10 Tf 100 700 Td (a) Tj ET",
     {"matrix": (0.01, 0, 0, -0.01, 0, 0), "procs": {**PROCS, "a": D1 + b"5 -70 50 70 re f"}}),
    ("a stroke", b"BT /F3 10 Tf 100 700 Td (a) Tj ET", {"procs": {**PROCS, "a": D1 + b"20 w 10 10 m 50 60 l S"}}),
])
def test_the_ink_cell_is_where_pdfium_paints_the_glyph(case, content, font):
    data = page(content, **font)
    g = cells(data).glyphs[0]
    painted = ink(data)
    assert close(g.bbox, painted, 1.1 if case == "a stroke" else 0.3), (g.bbox, painted)   # a stroke's ends are butt, the cell errs large
    assert g.bbox[0] <= painted[0] + 0.3 and g.bbox[3] >= painted[3] - 0.3


@pytest.mark.parametrize("case, font", [
    ("a matrix that slants", {"matrix": (0.01, 0, 0.002, 0.01, 0, 0)}),
    ("a procedure that draws a picture",
     {"procs": {**PROCS, "b": D1 + b"q 50 0 0 70 5 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q"}}),
    ("a procedure that shows text", {"procs": {**PROCS, "b": D1 + b"BT /F1 10 Tf (x) Tj ET"}}),
    ("a procedure that draws a form", {"procs": {**PROCS, "b": D1 + b"/Fm1 Do"}}),
    ("a procedure that paints a shading", {"procs": {**PROCS, "b": D1 + b"/Sh1 sh"}}),
    ("a procedure that fills with a pattern", {"procs": {**PROCS, "b": D1 + b"/Pattern cs /P1 scn 0 0 50 70 re f"}}),
    ("a procedure that sets a graphics state", {"procs": {**PROCS, "b": D1 + b"/G1 gs 0 0 50 70 re f"}}),
])
def test_a_type3_font_whose_ink_cannot_be_measured_is_still_refused(case, font):
    """One glyph is enough: the whole font is left unmeasured, and a box on
    its text makes the page a picture."""
    data = page(**font)
    c = cells(data)
    assert c.all_unsupported() == ["Type3 font"] and not c.glyphs
    Round(data, {0: [(99, 695, 107, 710)]}).flat(0, "not removed: Type3 font")


def test_an_encoding_without_glyph_names_is_refused():
    def build(pdf, res):
        font = type3(pdf)
        font["/Encoding"] = Name.WinAnsiEncoding
        res["/Font"]["/F3"] = font
    assert cells(pdf_of(LINE, build=build)).all_unsupported() == ["Type3 font"]


# --- removing, and the four checks -----------------------------------------------------------------

def test_a_type3_glyph_under_a_box_goes_and_its_neighbours_stay():
    data = page()
    box = (112.2, 697, 117.8, 708)                    # the "b": the third glyph
    g = cells(data).glyphs
    assert [under(x, [box]) for x in g] == [False, False, True, False, False, False]
    r = Round(data, {0: [box]}).ok()
    assert r.pages[0].removal.glyphs == 1
    after = cells(r.data).glyphs
    assert [x.cid for x in after] == [97, 97, 115, 97, 98]
    assert [round(x.origin[0], 2) for x in after] == [100, 106, 118, 121, 127]      # every one where it was
    assert close(ink(r.data), (100.5, 698, 132.5, 707))


def test_a_box_over_the_empty_part_of_a_type3_line_takes_no_glyph():
    """Where pdfminer's box says the glyphs are (the font's box, 114 pt off)
    there is no ink: a box there removes nothing."""
    data = page()
    plumber = cells(data).glyphs[0].plumber
    pdf = pikepdf.open(io.BytesIO(data))
    done = remove(pdf, pdf.pages[0], [(plumber[0] - 1, plumber[1] - 1, plumber[2] + 30, plumber[3] + 1)], Fonts(data))
    assert done.glyphs == 0 and not done.cannot


def test_a_type3_glyph_left_under_a_box_fails_check_c():
    """By its origin. Nothing was removed, so the glyph that had to go
    is still read where it was drawn."""
    data = page()
    failed = check_pages(data, data, {0: [(112.2, 697, 117.8, 708)]})[0]
    assert any(w.startswith("(c) PDFium reads 1 character(s) under a box") for w in failed), failed


def test_a_type3_glyph_that_stays_with_its_origin_in_the_box_passes_check_c():
    """PDFium's box for a Type3 character is its `d1` box (200 pt here),
    whose middle says nothing. The second "a" starts at 106 and paints from
    106.5: a box that ends at 106.3 takes the first "a" alone."""
    data = page()
    box = (100.2, 697, 106.3, 708)
    assert [under(x, [box]) for x in cells(data).glyphs][:2] == [True, False]
    Round(data, {0: [box]}).ok()


def test_a_lost_type3_glyph_that_draws_ink_fails_check_d_and_a_blank_one_does_not():
    """In "PDFium no longer reads", a Type3 glyph that paints nothing
    counts as a space. A glyph that paints, lost outside the box, still fails."""
    data = page()
    box = (112.2, 697, 117.8, 708)
    after = removed(data, [box])
    expected = verify._expected(data, [0], {0: [box]}, verify.UNDER)[0]
    miner_before, miner_after = verify.pdfminer_chars(data, [0])[0], verify.pdfminer_chars(after, [0])[0]
    pdfium_before, pdfium_after = verify._pdfium(data, [0], {0: [box]})[0], verify._pdfium(after, [0], {0: [box]})[0]
    assert verify._outside(0, [box], {**expected, "ignored": []}, miner_before, miner_after, pdfium_before, pdfium_after) == []

    def without(x: float) -> dict:
        return {**pdfium_after, "origins": [o for o in pdfium_after["origins"] if abs(o[0] - x) > 0.1]}
    assert len(without(118)["origins"]) == len(without(121)["origins"]) == len(pdfium_after["origins"]) - 1
    assert verify._outside(0, [box], {**expected, "ignored": []}, miner_before, miner_after, pdfium_before, without(118)) == []      # the space
    lost = verify._outside(0, [box], {**expected, "ignored": []}, miner_before, miner_after, pdfium_before, without(121))             # an "a"
    assert lost == ["(d) PDFium no longer reads 1 character(s) outside the boxes"]


def test_a_type3_glyph_truly_lost_outside_the_box_fails_the_round():
    """The whole of (d): the file loses the "b" under the box and, wrongly,
    the last "a" as well."""
    data = page()
    box = (112.2, 697, 117.8, 708)
    after = removed(data, [box, (121.2, 697, 126.8, 708)])
    failed = check_pages(data, after, {0: [box]})[0]
    assert any(w.startswith("(d)") for w in failed) and any(w.startswith("(b)") for w in failed), failed


def test_type3_text_beside_other_text_and_in_a_form():
    def build(pdf, res):
        f3 = type3(pdf)
        res["/Font"]["/F3"] = f3
        res["/XObject"] = Dictionary(Fm1=pdf.make_stream(
            b"BT /F3 10 Tf 100 600 Td (aab) Tj ET", Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 612, 792]),
            Resources=Dictionary(Font=Dictionary(F3=f3))))
    data = pdf_of(LINE + b" " + HELLO.replace(b"700", b"650") + b" /Fm1 Do", build=build)
    r = Round(data, {0: [(105.8, 597, 112.2, 608), (126.8, 697, 134, 708)]}).ok()     # the form's second "a"; the line's last "b"
    assert r.pages[0].removal.glyphs == 2 and r.pages[0].removal.forms == 1


def test_a_pictures_box_on_a_page_with_type3_text_keeps_the_text():
    """With Type3 text unmeasured, check
    (d) could not run and the page lost its text when only its picture was to go."""
    def build(pdf, res):
        res["/Font"]["/F3"] = type3(pdf)
        res["/XObject"] = Dictionary(Im1=IMAGES["RGB"](pdf))
    data = pdf_of(DRAW + b" " + LINE, build=build)
    r = Round(data, {}, image_boxes={0: [(60, 70, 120, 120)]}).ok()
    assert r.pages[0].image_removal.images_out == 1 and len(cells(r.data).glyphs) == 6
    r.absent(NOISE.tobytes())


def test_the_file_saved_after_removing_type3_text_reads_the_same_twice():
    data = page()
    box = [(112.2, 697, 117.8, 708)]
    assert removed(data, box) == removed(data, box) and saved(pikepdf.open(io.BytesIO(removed(data, box))))
