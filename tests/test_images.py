"""pdf_expunge.images and the image and drawing steps of pdf_expunge.remove,
on made-up pages. The image is 4 samples wide and 4 high, drawn from x 50 to
250 and y 60 to 160: a sample is 50 pt wide and 25 pt tall, row 0 at the top.
TOP_RIGHT covers the two right columns of the two top rows.
"""
from __future__ import annotations

import io

import numpy as np
import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name
from PIL import Image
from test_remove import Doc

from pdf_expunge.content import Fonts, layout
from pdf_expunge.images import covers_all, grid_boxes
from pdf_expunge.remove import KEEP, WHOLE, remove

DRAW = b"q 200 0 0 100 50 60 cm /Im1 Do Q"
TOP_RIGHT = (151, 111, 260, 170)
ALL = (40, 50, 260, 170)
HOLE = [(r, c) for r in (0, 1) for c in (2, 3)]


def image(pdf, data: bytes, *, w: int = 4, h: int = 4, bpc: int = 8, **keys):
    return pdf.make_stream(data, Type=Name.XObject, Subtype=Name.Image, Width=w, Height=h,
                           BitsPerComponent=bpc, **keys)


def doc_with(make, *contents: bytes) -> Doc:
    def build(pdf, resources):
        resources["/XObject"] = Dictionary(Im1=make(pdf))
    return Doc(*(contents or (DRAW,)), build=build)


KEEP_OPEN: list = []          # an object does not keep its document open


def saved(doc: Doc):
    data = doc._bytes(doc.pdf)
    pdf = pikepdf.open(io.BytesIO(data))
    KEEP_OPEN.append(pdf)
    return pdf, Fonts(data)


def drawn(doc: Doc, page: int = 0) -> list:
    """The images the saved page draws, forms entered."""
    pdf, fonts = saved(doc)

    def walk(content):
        yield from content.images
        for use in content.forms:
            yield from walk(use.content)
    return [u.obj for u in walk(layout(pdf.pages[page], fonts))]


def samples(obj, n: int) -> np.ndarray:
    return np.frombuffer(obj.read_bytes(), dtype=np.uint8).reshape(int(obj.Height), int(obj.Width), n)


def go(doc: Doc, boxes, page: int = 0, **kw):
    return remove(doc.pdf, doc.pdf.pages[page], boxes, doc.fonts, **kw)


RGB = bytes(range(10, 58))           # 4 x 4 x 3, no sample white


def test_grid_boxes_are_whole_samples_with_rows_from_the_top():
    ctm = (200, 0, 0, 100, 50, 60)
    assert grid_boxes(ctm, 4, 4, [TOP_RIGHT]) == [(2, 0, 4, 2)]
    assert grid_boxes(ctm, 4, 4, [(0, 0, 49, 59)]) == []
    assert grid_boxes(ctm, 4, 4, [(99, 84, 101, 86)]) == [(0, 2, 2, 4)]        # a corner of four samples
    assert covers_all(4, 4, [(0, 0, 2, 4), (2, 0, 4, 4)]) and not covers_all(4, 4, [(0, 0, 2, 4), (2, 0, 4, 3)])


def test_a_corner_is_blanked_and_every_other_sample_is_the_same():
    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB))
    done = go(doc, [TOP_RIGHT])
    assert (done.images, done.images_out, done.cannot) == (1, 0, [])
    [new] = drawn(doc)
    px, old = samples(new, 3), np.frombuffer(RGB, dtype=np.uint8).reshape(4, 4, 3)
    for r in range(4):
        for c in range(4):
            assert px[r, c].tolist() == ([255, 255, 255] if (r, c) in HOLE else old[r, c].tolist())
    assert new.ColorSpace == Name.DeviceRGB and new.Filter == Name.FlateDecode


def test_an_image_another_page_draws_keeps_its_samples_there():
    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB), DRAW, DRAW)
    go(doc, [TOP_RIGHT])
    assert samples(drawn(doc, 0)[0], 3)[0, 3].tolist() == [255, 255, 255]
    assert drawn(doc, 1)[0].read_bytes() == RGB


@pytest.mark.parametrize("keys, data, bpc, n, hole", [
    ({"ColorSpace": Name.DeviceGray}, bytes(range(16)), 8, 1, [255]),
    ({"ColorSpace": Name.DeviceGray, "Decode": Array([1, 0])}, bytes(range(1, 17)), 8, 1, [0]),
    ({"ColorSpace": Name.DeviceCMYK}, bytes(range(1, 65)), 8, 4, [0, 0, 0, 0]),
    ({"ColorSpace": Array([Name.Indexed, Name.DeviceRGB, 2, pikepdf.String(b"\x00\x00\x00\xf0\xf0\xf0\x80\x80\x80")])},
     bytes([0, 2] * 8), 8, 1, [1]),
    ({"ColorSpace": Array([Name.Lab, Dictionary(WhitePoint=Array([0.95, 1, 1.09]))])}, bytes(range(1, 49)), 8, 3,
     [255, 128, 128]),
])
def test_the_hole_is_paper_in_the_images_own_colour_space(keys, data, bpc, n, hole):
    doc = doc_with(lambda pdf: image(pdf, data, bpc=bpc, **keys))
    was = doc.pdf.pages[0].Resources.XObject.Im1
    assert go(doc, [TOP_RIGHT]).images == 1
    [new] = drawn(doc)
    px, old = samples(new, n), np.frombuffer(data, dtype=np.uint8).reshape(4, 4, n)
    assert all(px[r, c].tolist() == hole for r, c in HOLE)
    assert (px[2:] == old[2:]).all() and (px[:2, :2] == old[:2, :2]).all()
    assert new.ColorSpace == was.ColorSpace
    assert new.get("/Decode") == keys.get("Decode")


def test_one_bit_stays_one_bit_and_sixteen_stays_sixteen():
    doc = doc_with(lambda pdf: image(pdf, bytes([0b01010000] * 4), bpc=1, ColorSpace=Name.DeviceGray))
    go(doc, [TOP_RIGHT])
    [new] = drawn(doc)
    assert int(new.BitsPerComponent) == 1
    assert new.read_bytes() == bytes([0b01110000, 0b01110000, 0b01010000, 0b01010000])

    doc = doc_with(lambda pdf: image(pdf, bytes(range(32)), bpc=16, ColorSpace=Name.DeviceGray))
    go(doc, [TOP_RIGHT])
    [new] = drawn(doc)
    assert new.read_bytes() == bytes([0, 1, 2, 3, 255, 255, 255, 255, 8, 9, 10, 11, 255, 255, 255, 255, *range(16, 32)])


def test_a_stencil_stops_painting_under_the_box():
    doc = doc_with(lambda pdf: image(pdf, bytes(4), bpc=1, ImageMask=True))            # 0 paints: all painted
    go(doc, [TOP_RIGHT])
    [new] = drawn(doc)
    assert new.ImageMask and new.read_bytes() == bytes([0b00110000, 0b00110000, 0, 0])

    doc = doc_with(lambda pdf: image(pdf, bytes([0xF0] * 4), bpc=1, ImageMask=True, Decode=Array([1, 0])))
    go(doc, [TOP_RIGHT])
    assert drawn(doc)[0].read_bytes() == bytes([0b11000000, 0b11000000, 0xF0, 0xF0])


def test_the_soft_mask_is_opaque_and_the_mask_painted_under_the_box():
    def soft(pdf):
        mask = image(pdf, bytes(16), ColorSpace=Name.DeviceGray)                       # all transparent
        return image(pdf, RGB, ColorSpace=Name.DeviceRGB, SMask=mask)
    doc = doc_with(soft)
    was = doc.pdf.pages[0].Resources.XObject.Im1
    go(doc, [TOP_RIGHT])
    [new] = drawn(doc)
    alpha = samples(new.SMask, 1)[:, :, 0]
    assert alpha[:2, 2:].tolist() == [[255, 255]] * 2 and alpha.sum() == 4 * 255
    assert was.SMask.read_bytes() == bytes(16)                  # the old mask is as it was

    def masked(pdf):
        mask = image(pdf, bytes([0xF0] * 4), bpc=1, ImageMask=True)                    # 1 masks out: all hidden
        return image(pdf, RGB, ColorSpace=Name.DeviceRGB, Mask=mask)
    doc = doc_with(masked)
    go(doc, [TOP_RIGHT])
    assert drawn(doc)[0].Mask.read_bytes() == bytes([0b11000000, 0b11000000, 0xF0, 0xF0])


def test_a_soft_mask_of_another_size_is_blanked_on_its_own_grid():
    def soft(pdf):
        mask = image(pdf, bytes(4), w=2, h=2, ColorSpace=Name.DeviceGray)
        return image(pdf, RGB, ColorSpace=Name.DeviceRGB, SMask=mask)
    doc = doc_with(soft)
    go(doc, [TOP_RIGHT])
    assert drawn(doc)[0].SMask.read_bytes() == bytes([0, 255, 0, 0])


def jpeg(mode: str, size=(16, 16)) -> bytes:
    px = np.zeros((size[1], size[0], len(mode)), dtype=np.uint8)
    px[:, :, 0] = 90
    px[:, :, -1] = 40
    buf = io.BytesIO()
    Image.fromarray(px[:, :, 0] if mode == "L" else px, mode).save(buf, "JPEG", quality=95)
    return buf.getvalue()


@pytest.mark.parametrize("mode, space, n", [("L", Name.DeviceGray, 1), ("RGB", Name.DeviceRGB, 3)])
def test_a_jpeg_keeps_its_samples_outside_the_box_and_its_colour_space(mode, space, n):
    data = jpeg(mode)
    doc = doc_with(lambda pdf: image(pdf, data, w=16, h=16, ColorSpace=space, Filter=Name.DCTDecode))
    assert go(doc, [TOP_RIGHT]).images == 1
    [new] = drawn(doc)
    px = samples(new, n)
    old = np.asarray(Image.open(io.BytesIO(data))).reshape(16, 16, n)
    assert (px[:8, 8:] == 255).all()
    assert (px[8:] == old[8:]).all() and (px[:8, :8] == old[:8, :8]).all()
    assert new.ColorSpace == space and new.Filter == Name.FlateDecode


def test_a_jpeg_under_another_filter_is_read_too():
    import zlib
    data = jpeg("RGB")

    def make(pdf):
        return image(pdf, zlib.compress(data), w=16, h=16, ColorSpace=Name.DeviceRGB,
                     Filter=Array([Name.FlateDecode, Name.DCTDecode]))
    doc = doc_with(make)
    assert go(doc, [TOP_RIGHT]).images == 1
    assert (samples(drawn(doc)[0], 3)[:8, 8:] == 255).all()


def test_a_cmyk_jpeg_is_written_as_pdfium_shows_it():
    data = jpeg("CMYK")
    doc = doc_with(lambda pdf: image(pdf, data, w=16, h=16, ColorSpace=Name.DeviceCMYK, Filter=Name.DCTDecode))
    done = go(doc, [TOP_RIGHT])
    assert (done.images, done.images_out) == (1, 0)
    [new] = drawn(doc)
    assert new.ColorSpace == Name.DeviceRGB and new.get("/Decode") is None
    px = samples(new, 3)
    assert (px[:8, 8:] == 255).all() and not (px[8:] == 255).any()


def test_an_image_the_boxes_cover_goes_whole():
    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB))
    done = go(doc, [(40, 50, 151, 170), (149, 50, 260, 170)])              # two boxes, together all of it
    assert (done.images, done.images_out, done.unread) == (0, 1, [])
    assert drawn(doc) == []
    assert RGB not in doc.every_stream()


def test_an_image_that_cannot_be_read_goes_whole_and_says_why(monkeypatch):
    monkeypatch.setattr("pdf_expunge.images._shown", lambda pdf, image: None)        # PDFium cannot show it either
    doc = doc_with(lambda pdf: image(pdf, b"not jbig2", bpc=1, ColorSpace=Name.DeviceGray, Filter=Name.JBIG2Decode))
    done = go(doc, [TOP_RIGHT])
    assert (done.images, done.images_out, done.unread) == (0, 1, ["image that cannot be read"])
    assert drawn(doc) == [] and done.changed


def test_the_old_image_and_the_old_form_are_not_in_the_saved_file():
    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB))
    go(doc, [TOP_RIGHT])
    assert RGB not in doc.every_stream()

    def build(pdf, resources):
        form = pdf.make_stream(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET")
        form["/Type"], form["/Subtype"], form["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 612, 792])
        resources["/XObject"] = Dictionary(Fm1=form)
    doc = Doc(b"/Fm1 Do", build=build)
    assert go(doc, [(127.5, 695, 160, 712)]).forms == 1
    assert b"World" not in doc.every_stream() and doc.text() == "Hello"


def test_an_image_no_box_touches_is_left_alone():
    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB))
    done = go(doc, [(300, 300, 400, 400)])
    assert not done.changed
    assert doc.pdf.pages[0].Contents.read_bytes() == DRAW


def test_whole_takes_every_image_a_box_touches_and_keep_takes_none():
    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB),
                   DRAW + b" q 10 0 0 10 400 400 cm /Im1 Do Q BT /F1 10 Tf 240 150 Td (Hello) Tj ET")
    done = go(doc, [TOP_RIGHT], text=False, images=WHOLE, drawings=False)
    assert (done.images_out, done.glyphs) == (1, 0)
    assert len(drawn(doc)) == 1 and "Hello" in doc.text()

    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB))
    assert not go(doc, [TOP_RIGHT], images=KEEP).changed


def test_an_inline_image_a_box_touches_goes_whole():
    inline = b"q 200 0 0 100 50 60 cm BI /W 2 /H 2 /CS /G /BPC 8 ID \x10\x20\x30\x40 EI Q"
    doc = Doc(inline + b" BT /F1 10 Tf 300 700 Td (Hello) Tj ET")
    done = go(doc, [TOP_RIGHT])
    assert done.images_out == 1
    assert b"BI" not in doc.pdf.pages[0].Contents.read_bytes() and doc.text() == "Hello"


def test_an_image_in_a_form_is_blanked_for_this_place_only():
    def build(pdf):
        form = pdf.make_stream(DRAW)
        form["/Type"], form["/Subtype"], form["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 612, 792])
        form["/Resources"] = Dictionary(XObject=Dictionary(Im1=image(pdf, RGB, ColorSpace=Name.DeviceRGB)))
        return form
    doc = doc_with(build, b"/Im1 Do q 1 0 0 1 0 300 cm /Im1 Do Q")
    done = go(doc, [TOP_RIGHT])
    assert (done.images, done.forms) == (1, 1)
    low, high = drawn(doc)
    assert samples(low, 3)[0, 3].tolist() == [255, 255, 255] and high.read_bytes() == RGB


def test_a_turned_image_loses_the_upright_box_around_the_box():
    # turned a quarter: the image's x runs up the page, from y 100 to 300
    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB), b"q 0 200 -100 0 300 100 cm /Im1 Do Q")
    assert go(doc, [(260, 210, 310, 310)]).images == 1          # the page's right, upper part of the image
    px = samples(drawn(doc)[0], 3)
    blank = (px == 255).all(axis=2)
    assert blank.sum() == 4 and blank[2:, 2:].all()             # the image's own bottom right


# --- drawings ---------------------------------------------------------------

def content_of(doc: Doc, page: int = 0) -> bytes:
    return saved(doc)[0].pages[page].Contents.read_bytes()


def test_a_drawing_one_box_covers_goes_and_the_rest_stay():
    doc = Doc(b"0 0 1 rg 100 100 20 10 re f 1 0 0 RG 300 300 m 350 300 l S 100 400 20 10 re f")
    done = go(doc, [(90, 90, 130, 120)])
    assert done.drawings == 1 and not done.cannot
    out = content_of(doc)
    assert b"100 100 20 10 re" not in out and b"300 300 m" in out and b"100 400 20 10 re" in out
    assert b"0 0 1 rg" in out                                   # the colour set before it is not its


def test_a_drawing_partly_under_a_box_stays():
    doc = Doc(b"100 100 20 10 re f")
    assert not go(doc, [(90, 90, 110, 120)]).changed


def test_two_boxes_that_together_cover_a_drawing_do_not_remove_it():
    doc = Doc(b"100 100 20 10 re f")
    assert not go(doc, [(90, 90, 110, 120), (110, 90, 130, 120)]).changed


def test_a_path_that_clips_is_never_touched():
    doc = Doc(b"q 100 100 20 10 re W n 0 0 612 792 re f Q q 100 100 20 10 re W f Q")
    assert not go(doc, [(90, 90, 130, 120)]).changed


def test_a_stroke_counts_with_its_width():
    line = b"8 w 100 105 m 120 105 l S"
    assert not go(Doc(line), [(98, 103, 122, 107)]).changed                # 4 pt of ink each side
    assert go(Doc(line), [(95, 100, 125, 110)]).drawings == 1
    assert go(Doc(b"2 0 0 2 0 0 cm 2 w 50 52.5 m 60 52.5 l S"), [(95, 100, 125, 110)]).drawings == 1


def test_a_curve_goes_by_its_control_points():
    curve = b"100 100 m 100 140 120 140 120 100 c f"
    assert not go(Doc(curve), [(95, 95, 125, 135)]).changed                # drawn inside, control points outside
    assert go(Doc(curve), [(95, 95, 125, 145)]).drawings == 1


def test_a_drawing_in_a_form_goes_for_this_place_only():
    def build(pdf, resources):
        form = pdf.make_stream(b"100 100 20 10 re f")
        form["/Type"], form["/Subtype"], form["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 612, 792])
        resources["/XObject"] = Dictionary(Fm1=form)
    doc = Doc(b"/Fm1 Do q 1 0 0 1 0 300 cm /Fm1 Do Q", build=build)
    done = go(doc, [(90, 90, 130, 120)])
    assert (done.drawings, done.forms) == (1, 1)
    pdf, fonts = saved(doc)
    first, second = layout(pdf.pages[0], fonts).forms
    assert not first.content.paths and len(second.content.paths) == 1


def test_text_images_and_drawings_go_together():
    doc = doc_with(lambda pdf: image(pdf, RGB, ColorSpace=Name.DeviceRGB),
                   DRAW + b" BT /F1 10 Tf 160 130 Td (Hello) Tj ET 160 125 28 1 re f")
    done = go(doc, [(155, 115, 195, 145)])
    assert (done.glyphs, done.images, done.drawings, done.cannot) == (5, 1, 1, [])
    assert doc.text() == ""


def test_pictures_only_does_not_mind_text_it_could_not_remove():
    def build(pdf, resources):
        # a glyph that draws a picture: its ink cannot be measured
        glyph = pdf.make_stream(b"500 0 d0 q 500 0 0 500 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q")
        resources["/Font"]["/F3"] = pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.Type3, FontBBox=Array([0, 0, 1000, 1000]),
            FontMatrix=Array([0.001, 0, 0, 0.001, 0, 0]), CharProcs=Dictionary(a=glyph),
            Encoding=Dictionary(Type=Name.Encoding, Differences=Array([72, Name("/a")])),
            FirstChar=72, LastChar=72, Widths=Array([500])))
        resources["/XObject"] = Dictionary(Im1=image(pdf, RGB, ColorSpace=Name.DeviceRGB))
    page = DRAW + b" BT /F3 10 Tf 160 130 Td (H) Tj ET"
    assert go(Doc(page, build=build), [TOP_RIGHT]).cannot == ["Type3 font"]
    assert go(Doc(page, build=build), [TOP_RIGHT], text=False, images=WHOLE, drawings=False).images_out == 1
