"""Check (d) and CID fonts: where a glyph of a CID font went, PDFium
may read it up to CID_ALONG_TOL further along its line than the layout
draws it (0.5 pt as a rule, rarely 0.75); that is not a character lost
outside the boxes. Across the line, and in any other font, ORIGIN_TOL as
before. A character truly lost beside a removed one is still caught by
check (d) as a whole, down to the tiniest text.
"""
from __future__ import annotations

from types import SimpleNamespace as G

import pytest
from pdfminer.pdffont import PDFCIDFont, PDFType1Font
from test_verify import box_over, pdf_of, removed

from pdf_expunge import verify
from pdf_expunge.verify import check_pages

CID = PDFCIDFont.__new__(PDFCIDFont)
TYPE1 = PDFType1Font.__new__(PDFType1Font)


def glyph(x, y, font, turned=False):
    """A glyph of size 10 at (x, y); along +x, or along +y when turned."""
    quad = (((x, y), (x + 5, y), (x + 5, y + 10), (x, y + 10)) if not turned
            else ((x, y), (x, y + 5), (x - 10, y + 5), (x - 10, y)))
    return G(cid=1, origin=(x, y), quad=quad, font=font)


def lost(font, read_at, turned=False) -> list[str]:
    """Check (d) on a line of three glyphs whose middle one went, PDFium
    having read that one at `read_at` before."""
    if turned:
        gs = [glyph(100, 700, font, True), glyph(100, 710, font, True), glyph(100, 720, font, True)]
        before = [(100, 700), read_at, (100, 720)]
    else:
        gs = [glyph(100, 700, font), glyph(110, 700, font), glyph(120, 700, font)]
        before = [(100, 700), read_at, (120, 700)]
    expected = {"glyphs": gs, "removed": [False, True, False]}
    miner_before = [((g.origin[0], g.origin[1], g.origin[0] + 5, g.origin[1] + 10), 1) for g in gs]
    pdfium_before = {"origins": before, "inked": before}
    pdfium_after = {"origins": [before[0], before[2]]}
    return verify._outside(0, [], expected, miner_before, [miner_before[0], miner_before[2]], pdfium_before, pdfium_after)


def test_a_cid_glyph_that_went_read_further_along_its_line_is_not_lost():
    assert lost(CID, (110.45, 700)) == []
    assert lost(CID, (110.7, 700)) == []
    assert lost(CID, (110.2, 700)) == []                         # as before


@pytest.mark.parametrize("font, read_at, turned", [
    (TYPE1, (110.45, 700), False),          # another font: as before
    (CID, (110.8, 700), False),             # past CID_ALONG_TOL
    (CID, (110, 700.4), False),             # across the line
    (CID, (100.4, 710), True),              # across a turned line
])
def test_otherwise_it_is_still_a_character_lost(font, read_at, turned):
    assert lost(font, read_at, turned) == ["(d) PDFium no longer reads 1 character(s) outside the boxes"]


def test_along_a_turned_line_is_along_its_own_direction():
    assert lost(CID, (100, 710.5), turned=True) == []


@pytest.mark.parametrize("font", [1, 2])
@pytest.mark.parametrize("size", [1, 1.5, 2, 3, 4, 10])
def test_a_neighbour_truly_lost_is_caught_by_check_d_at_every_size(font, size):
    """The worst case: the box over one character, the redactor also taking
    the next one, outside the box. However tiny the text, (d) fails."""
    line = b"(HelloWorld)" if font == 1 else b"<00030004000300040003000400030004>"
    data = pdf_of(b"BT /F%d %g Tf 100 700 Td %s Tj ET" % (font, size, line))
    after = removed(data, [box_over(data, 3, 5)])
    fails = check_pages(data, after, {0: [box_over(data, 3, 4)]})[0]
    assert any(f.startswith("(d)") for f in fails), fails
