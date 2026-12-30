"""Where the layout finds a page's pictures, on made-up pages: in the page,
in the forms it draws, and in the tiling patterns it paints with."""
from __future__ import annotations

import io
import zlib

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name

from pdf_expunge.content import Fonts, layout


def made_up(content: bytes, *, turned: bool = False, form: bytes | None = None) -> bytes:
    """One page drawing `content`, nobody's text: Im1 a picture, Im2 the same
    with a colour-key mask, Mk1 a stencil mask, Fm1 a form drawing `form`,
    Sh1 a gradient and P2 a pattern of it, P1 a pattern of Im1, G1 20%
    opacity, F1 Helvetica and F3 a Type3 font."""
    pdf = pikepdf.new()
    grey = zlib.compress(bytes(range(200)))
    im = pdf.make_stream(grey, Type=Name.XObject, Subtype=Name.Image, Width=20, Height=10,
                         ColorSpace=Name.DeviceGray, BitsPerComponent=8, Filter=Name.FlateDecode)
    keyed = pdf.make_stream(grey, Type=Name.XObject, Subtype=Name.Image, Width=20, Height=10,
                            ColorSpace=Name.DeviceGray, BitsPerComponent=8, Filter=Name.FlateDecode, Mask=Array([0, 40]))
    mask = pdf.make_stream(zlib.compress(bytes(40)), Type=Name.XObject, Subtype=Name.Image, Width=16, Height=20,
                           ImageMask=True, BitsPerComponent=1, Filter=Name.FlateDecode)
    helv = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica))
    t3 = pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.Type3, FontBBox=Array([0, 0, 500, 500]), FontMatrix=Array([0.001, 0, 0, 0.001, 0, 0]),
        CharProcs=Dictionary(a=pdf.make_stream(b"500 0 0 0 500 500 d1 0 0 500 500 re f")),
        Encoding=Dictionary(Type=Name.Encoding, Differences=Array([97, Name.a])),
        FirstChar=97, LastChar=97, Widths=Array([500]), Resources=Dictionary()))
    shading = pdf.make_indirect(Dictionary(ShadingType=2, ColorSpace=Name.DeviceRGB, Coords=Array([50, 0, 350, 0]),
                                           Function=Dictionary(FunctionType=2, Domain=Array([0, 1]), N=1,
                                                               C0=Array([1, 1, 1]), C1=Array([0, 0, 0.5]))))
    tiles = pdf.make_stream(b"q 20 0 0 10 0 0 cm /Im1 Do Q", Type=Name.Pattern, PatternType=1, PaintType=1, TilingType=1,
                            BBox=Array([0, 0, 20, 10]), XStep=20, YStep=10, Resources=Dictionary(XObject=Dictionary(Im1=im)))
    res = Dictionary(XObject=Dictionary(Im1=im, Im2=keyed, Mk1=mask), Font=Dictionary(F1=helv, F3=t3),
                     Shading=Dictionary(Sh1=shading), ExtGState=Dictionary(G1=Dictionary(ca=0.2, CA=0.2)),
                     Pattern=Dictionary(P1=tiles, P2=Dictionary(Type=Name.Pattern, PatternType=2, Shading=shading)))
    if form is not None:
        res.XObject.Fm1 = pdf.make_stream(form, Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 612, 792]),
                                          Resources=Dictionary(XObject=Dictionary(Im1=im), Font=Dictionary(F1=helv)))
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = res
    page.obj.Contents = pdf.make_stream(content)
    if turned:
        page.obj.Rotate = 90
        page.obj.CropBox = Array([40, 30, 580, 760])
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def read(content: bytes, **kw):
    data = made_up(content, **kw)
    with pikepdf.open(io.BytesIO(data)) as pdf:
        return layout(pdf.pages[0], Fonts(data))


def places(content) -> list[tuple]:
    """Lower left corner, width and height of each upright picture, forms entered."""
    out = [(use.ctm[4], use.ctm[5], use.ctm[0], use.ctm[3]) for use in content.images]
    for form in content.forms:
        out += places(form.content)
    return sorted(out)


@pytest.mark.parametrize("content, kw, where", [
    (b"q 200 0 0 100 50 600 cm /Im1 Do Q", {}, [(50, 600, 200, 100)]),
    (b"q 200 0 0 100 50 600 cm BI /W 4 /H 2 /CS /G /BPC 8 ID \x10\x20\x30\x40\x50\x60\x70\x80 EI Q", {},
     [(50, 600, 200, 100)]),
    (b"q 1 0 0 1 30 -40 cm /Fm1 Do Q q 1 0 0 1 0 -300 cm /Fm1 Do Q", {"form": b"q 200 0 0 100 50 600 cm /Im1 Do Q"},
     [(50, 300, 200, 100), (80, 560, 200, 100)]),
    (b"q 0 0 1 rg 80 0 0 100 50 600 cm /Mk1 Do Q", {}, [(50, 600, 80, 100)]),
    (b"q /G1 gs 200 0 0 100 50 600 cm /Im1 Do Q", {}, [(50, 600, 200, 100)]),
    (b"q 200 0 0 100 150 500 cm /Im1 Do Q", {"turned": True}, [(150, 500, 200, 100)]),
    (b"q 50 600 300 20 re W n /Sh1 sh Q", {}, []),
], ids=["an image", "an inline image", "in a form drawn twice", "a stencil mask", "drawn see-through",
        "on a turned, cropped page", "a gradient is no image"])
def test_a_picture_is_found_where_it_is_drawn(content, kw, where):
    assert places(read(content, **kw)) == where


@pytest.mark.parametrize("case, content, kw, listed", [
    ("a path of one tile: the tile it lies in", b"q /Pattern cs /P1 scn 40 400 20 10 re f Q", {}, 1),
    ("a small path across tiles: each tile it touches", b"q /Pattern cs /P1 scn 55 405 10 10 re f Q", {}, 4),
    ("a path just wider than a tile: the origin's", b"q /Pattern cs /P1 scn 40 400 20.5 10 re f Q", {}, 1),
    ("two paths painted: twice", b"q /Pattern cs /P1 scn 50 400 300 200 re f 400 100 50 50 re f Q", {}, 2),
    ("a stroke", b"q /Pattern CS /P1 SCN 5 w 50 400 300 200 re S Q", {}, 1),
    ("filled and stroked: twice", b"q /Pattern cs /P1 scn /Pattern CS /P1 SCN 50 400 300 200 re B Q", {}, 2),
    ("the matrix when painted doesn't move it", b"q 2 0 0 2 0 0 cm /Pattern cs /P1 scn 50 200 100 100 re f Q", {}, 1),
    ("set and never painted", b"q /Pattern cs /P1 scn Q", {}, 0),
    ("another colour set before the path", b"q /Pattern cs /P1 scn 0 g 50 400 300 200 re f Q", {}, 0),
    ("the colour restored by Q", b"q /Pattern cs /P1 scn Q 50 400 300 200 re f", {}, 0),
    ("a path that only clips", b"q /Pattern cs /P1 scn 50 400 300 200 re W n Q", {}, 0),
    ("on a turned, cropped page", b"q /Pattern cs /P1 scn 50 400 300 200 re f Q", {"turned": True}, 1),
])
def test_a_tiling_patterns_image_is_listed_where_it_is_painted(case, content, kw, listed):
    assert len(read(content, **kw).pattern_images) == listed


def test_a_pattern_image_is_listed_and_never_one_of_the_pages_own():
    """The remover rewrites `Content.images`; a pattern's are kept apart."""
    content = read(b"q /Pattern cs /P1 scn 50 400 300 200 re f Q q 200 0 0 100 50 600 cm /Im1 Do Q")
    assert len(content.images) == 1 and len(content.pattern_images) == 1
    assert "text or a picture inside a pattern" in content.unsupported
