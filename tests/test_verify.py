"""pdf_expunge.verify and pdf_expunge.flatten on made-up pages: each check
fails on the damage it is for, and a page that fails is a picture of the
original with its boxes black. "Hello World" in 10 pt Helvetica at x 100,
y 700, as in tests/test_remove.py: "World" is 125.56 to 151.67.
"""
from __future__ import annotations

import io

import numpy as np
import pdfplumber
import pikepdf
import pypdfium2 as pdfium
import pytest
from pikepdf import Array, Dictionary, Name
from test_content import helvetica, identity_h

from pdf_expunge import verify
from pdf_expunge.content import Fonts, layout
from pdf_expunge.flatten import flatten, picture, redact_pages
from pdf_expunge.remove import remove
from pdf_expunge.verify import check_pages

HELLO = b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET"
WORLD = (127.5, 695, 160, 712)


def pdf_of(*contents: bytes, build=None, keys=None) -> bytes:
    """A made-up PDF, one 612 x 792 page per content, all sharing /F1
    Helvetica and /F2 a two-byte font. `build(pdf, resources)` may add to the
    resources, `keys(pdf, pages)` to the pages."""
    new = pikepdf.new()
    resources = new.make_indirect(Dictionary(Font=Dictionary(F1=helvetica(new), F2=identity_h(new))))
    if build:
        build(new, resources)
    for content in contents:
        new.add_blank_page(page_size=(612, 792))
        new.pages[-1].obj["/Contents"] = new.make_stream(content)
        new.pages[-1].obj["/Resources"] = resources
    if keys:
        keys(new, list(new.pages))
    return saved(new)


def saved(pdf: pikepdf.Pdf) -> bytes:
    buf = io.BytesIO()
    pdf.save(buf, deterministic_id=True)     # not one made from the clock
    return buf.getvalue()


def removed(data: bytes, boxes, page: int = 0, **kw) -> bytes:
    """The file after `remove`, saved."""
    pdf = pikepdf.open(io.BytesIO(data))
    done = remove(pdf, pdf.pages[page], boxes, Fonts(data), **kw)
    assert not done.cannot
    return saved(pdf)


def glyphs(data: bytes, page: int = 0) -> list:
    pdf = pikepdf.open(io.BytesIO(data))
    return list(layout(pdf.pages[page], Fonts(data)).all_glyphs())


def box_over(data: bytes, first: int, last: int, page: int = 0) -> tuple:
    """A box just inside the cells of glyphs `first` to `last` (drawing order,
    the end one past), so that no neighbour is under it."""
    gs = glyphs(data, page)[first:last]
    x0, y0 = min(g.bbox[0] for g in gs), min(g.bbox[1] for g in gs)
    x1, y1 = max(g.bbox[2] for g in gs), max(g.bbox[3] for g in gs)
    return (x0 + 0.05, y0 + 0.05, x1 - 0.05, y1 - 0.05)


def text(data: bytes, page: int = 0) -> str:
    with pdfplumber.open(io.BytesIO(data)) as doc:
        return doc.pages[page].extract_text() or ""


def drawn(data: bytes, page: int = 0, scale: float = 1.0) -> np.ndarray:
    """The page as displayed, grey."""
    doc = pdfium.PdfDocument(data)
    px = doc[page].render(scale=scale, grayscale=True).to_numpy()
    doc.close()
    return px[..., 0] if px.ndim == 3 else px


# --- each check fails on its own damage ----------------------------------------

def test_a_page_the_redactor_changed_properly_passes_all_four():
    data = pdf_of(HELLO + b" BT /F1 10 Tf 100 650 Td (Another line) Tj ET")
    assert check_pages(data, removed(data, [WORLD]), {0: [WORLD]}, {0: ["World"]}) == {0: []}


def test_a_the_read_back_finds_a_value_that_should_have_gone():
    data = pdf_of(HELLO + b" BT /F1 10 Tf 100 650 Td (World again) Tj ET")
    out = check_pages(data, removed(data, [WORLD]), {0: [WORLD]}, {0: ["world", "Hello World"]})
    assert out == {0: ["(a) 1 removed value(s) still in the page's text"]}


def test_b_a_drawing_away_from_the_boxes_that_went_is_seen():
    data = pdf_of(HELLO + b" 0 0 0 rg 300 300 40 40 re f")
    after = pdf_of(HELLO)
    out = check_pages(data, after, {0: [(300, 600, 400, 610)]})[0]
    assert len(out) == 1 and out[0].startswith("(b)") and "pixel(s) changed away from the boxes" in out[0]


def test_b_a_survivor_drawn_a_pixel_over_is_not_a_change():
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td (Hello World and more) Tj ET")
    box = box_over(data, 0, 2)                       # "He": the operator's first glyph goes
    assert check_pages(data, removed(data, [box]), {0: [box]}) == {0: []}


def test_b_the_rest_of_a_line_that_lost_a_word_must_still_be_drawn():
    """Both text readers still read "Hello" when it is painted over; only the
    picture knows, and the glyphs of a rewritten operator are judged apart."""
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td (Hello World and more) Tj ET")
    box = box_over(data, 6, 11)
    pdf = pikepdf.open(io.BytesIO(removed(data, [box])))
    pdf.pages[0].contents_add(b"1 g 95 695 28 14 re f", prepend=False)
    assert check_pages(data, saved(pdf), {0: [box]}) == {
        0: ["(b) 1 text operator(s) that lost a glyph no longer draw the rest as before"]}


def test_c_a_character_left_under_a_box():
    data = pdf_of(HELLO)
    assert check_pages(data, data, {0: [WORLD]})[0] == [
        "(c) PDFium reads 5 character(s) under a box",
        "(d) pdfminer reads other characters outside the boxes (6 expected, 11 read)"]


def image_doc(content: bytes = b"q 200 0 0 100 50 60 cm /Im1 Do Q") -> bytes:
    def build(pdf, resources):
        resources["/XObject"] = Dictionary(Im1=pdf.make_stream(
            bytes(range(10, 58)), Type=Name.XObject, Subtype=Name.Image, Width=4, Height=4,
            BitsPerComponent=8, ColorSpace=Name.DeviceRGB))
    return pdf_of(content, build=build)


def test_c_an_image_showing_something_under_a_box():
    data = image_doc()
    box = (100, 85, 250, 160)                                        # exactly over 3 x 3 of the 4 x 4 samples
    assert check_pages(data, data, {0: [box]})[0] == ["(c) 1 image(s) show something under a box"]
    assert check_pages(data, removed(data, [box]), {0: [box]}) == {0: []}


def test_c_one_sample_under_a_box_must_be_paper():
    data = image_doc()
    box = (151, 111, 260, 170)                                       # wholly over the top right sample only
    assert check_pages(data, data, {0: [box]})[0] == ["(c) 1 image(s) show something under a box"]
    assert check_pages(data, removed(data, [box]), {0: [box]}) == {0: []}


def test_c_an_image_at_a_slant_under_a_box_cannot_be_judged():
    data = image_doc(b"q 141 141 -70 70 200 100 cm /Im1 Do Q")          # turned 45 degrees
    out = check_pages(data, data, {0: [(200, 150, 260, 250)]})[0]
    assert "(c) 1 image(s) at a slant under a box, not judged" in out


def link_over(rect, uri: str = "https://example.org/someone"):
    def keys(pdf, pages):
        pages[0].obj["/Annots"] = Array([pdf.make_indirect(Dictionary(
            Type=Name.Annot, Subtype=Name.Link, Rect=Array(list(rect)), Border=Array([0, 0, 0]),
            A=Dictionary(S=Name.URI, URI=pikepdf.String(uri))))])
    return keys


def test_c_an_annotation_touching_a_box():
    data = pdf_of(HELLO, keys=link_over((125, 696, 152, 708)))
    after = removed(data, [WORLD])
    assert check_pages(data, after, {0: [WORLD]})[0] == ["(c) 1 annotation(s) touch a box"]
    data = pdf_of(HELLO, keys=link_over((300, 300, 320, 320)))
    assert check_pages(data, removed(data, [WORLD]), {0: [WORLD]}) == {0: []}


def test_d_a_character_outside_the_boxes_that_went_missing():
    data = pdf_of(HELLO + b" BT /F1 10 Tf 100 650 Td (Another) Tj ET")
    after = pdf_of(b"BT /F1 10 Tf 100 700 Td (Hello ) Tj ET BT /F1 10 Tf 100 650 Td (Anothe) Tj ET")
    out = check_pages(data, after, {0: [WORLD]})[0]
    assert "(d) pdfminer reads other characters outside the boxes (13 expected, 12 read, 1 missing)" in out


@pytest.mark.parametrize("dx, why", [
    (3, "(d) pdfminer reads 7 character(s) more than 2 pt from where they were"),
    (0.6, "(d) PDFium reads 7 character(s) where none was before"),
])
def test_d_a_character_outside_the_boxes_that_moved(dx, why):
    data = pdf_of(HELLO + b" BT /F1 10 Tf 100 650 Td (Another) Tj ET")
    after = pdf_of(b"BT /F1 10 Tf 100 700 Td (Hello ) Tj ET BT /F1 10 Tf %g 650 Td (Another) Tj ET" % (100 + dx))
    out = check_pages(data, after, {0: [WORLD]})[0]
    assert why in out


def test_d_a_character_only_pdfium_stops_reading():
    """pdfminer, whose font code the redactor shares, is not the only reader
    asked whether a character outside the boxes is still there."""
    from types import SimpleNamespace as G
    expected = {"glyphs": [G(cid=1, origin=(100, 700)), G(cid=2, origin=(110, 700)), G(cid=3, origin=(120, 700))],
           "removed": [False, True, False]}
    miner_before = [((100, 700, 105, 710), 1), ((110, 700, 115, 710), 2), ((120, 700, 125, 710), 3)]
    miner_after = [miner_before[0], miner_before[2]]
    pdfium_before = {"origins": [(100, 700), (110, 700), (120, 700)], "inked": [(100, 700), (110, 700), (120, 700)]}
    whole = {"origins": [(100, 700), (120, 700)]}
    assert verify._outside(0, [], expected, miner_before, miner_after, pdfium_before, whole) == []
    assert verify._outside(0, [], expected, miner_before, miner_after, pdfium_before, {"origins": [(100, 700)]}) == [
        "(d) PDFium no longer reads 1 character(s) outside the boxes"]


def test_d_a_space_pdfium_drops_beside_a_removed_word_is_not_a_loss():
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td (Hello World and more) Tj ET")
    box = box_over(data, 6, 11)                      # leaves two spaces side by side
    assert check_pages(data, removed(data, [box]), {0: [box]}) == {0: []}


def test_a_check_that_cannot_run_is_a_failure():
    data = pdf_of(HELLO)
    out = check_pages(data, b"not a pdf", {0: [WORLD]}, {0: ["World"]})[0]
    assert out and all("could not" in why for why in out)


def test_a_failure_never_holds_text_from_the_page():
    data = pdf_of(HELLO + b" BT /F1 10 Tf 100 650 Td (World again) Tj ET")
    out = check_pages(data, data, {0: [WORLD]}, {0: ["World"]})[0]
    assert out and not any("World" in why or "Hello" in why for why in out)


# --- the fallback: a picture of the original --------------------------------------

def test_a_failed_page_is_flattened_from_the_original_not_the_half_changed_page():
    data = pdf_of(HELLO + b" BT /F1 10 Tf 100 600 Td (Kept line) Tj ET")
    pdf = pikepdf.open(io.BytesIO(data))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"")             # a half-done page: everything gone
    flatten(pdf, 0, data, [WORLD], dpi=72)
    out = saved(pdf)
    px, want = drawn(out), picture(data, 0, [WORLD], dpi=72)[0].mean(axis=2)
    assert px.shape == want.shape and np.abs(px.astype(int) - want.astype(int)).max() <= 1
    assert (px[192 - 8:192 + 2, 110:140] < 128).any()                # "Kept line", 600 up the page, still drawn
    assert text(out) == ""
    every = b"".join(o.read_bytes() for o in pikepdf.open(io.BytesIO(out)).objects if isinstance(o, pikepdf.Stream))
    assert b"Hello" not in every and b"Kept" not in every


def test_every_box_is_black_on_the_picture_and_the_rest_is_the_page():
    data = pdf_of(HELLO)
    px, size = picture(data, 0, [WORLD], dpi=144)
    assert size == (612, 792) and px.shape == (1584, 1224, 3)
    k = 2
    assert (px[int((792 - 712) * k):int((792 - 695) * k), int(127.5 * k):int(160 * k)] == 0).all()
    assert (px[int((792 - 708) * k):int((792 - 698) * k), int(100 * k):int(124 * k)] < 128).any()     # "Hello"


@pytest.mark.parametrize("keys, size, where", [
    # turned a quarter: the page is shown 792 wide, 612 high, and user space (x, y) is at (y, x) on it
    (lambda pdf, pages: pages[0].obj.__setitem__("/Rotate", 90), (792, 612), lambda x, y: (y, x)),
    # turned by the page tree, not the page
    (lambda pdf, pages: pdf.Root.Pages.__setitem__("/Rotate", 270), (792, 612), lambda x, y: (792 - y, 612 - x)),
    # a CropBox that does not start at 0, 0
    (lambda pdf, pages: pages[0].obj.__setitem__("/CropBox", Array([50, 100, 562, 742])), (512, 642),
     lambda x, y: (x - 50, 742 - y)),
])
def test_the_picture_is_the_page_as_displayed(keys, size, where):
    data = pdf_of(HELLO, keys=keys)
    pdf = pikepdf.open(io.BytesIO(data))
    flatten(pdf, 0, data, [WORLD], dpi=72)
    out = saved(pdf)
    again = pikepdf.open(io.BytesIO(out))
    page = again.pages[0]
    assert [float(v) for v in page.mediabox] == [0, 0, *size] and int(page.obj.Rotate) == 0
    px = drawn(out)
    corners = [where(x, y) for x, y in ((128, 696), (159, 696), (128, 711), (159, 711))]
    cx0, cx1 = sorted((min(c[0] for c in corners), max(c[0] for c in corners)))
    cy0, cy1 = sorted((min(c[1] for c in corners), max(c[1] for c in corners)))
    assert (px[int(cy0) + 1:int(cy1), int(cx0) + 1:int(cx1)] < 16).all()            # the box, black
    assert (px < 16).sum() < 1.5 * (cx1 - cx0 + 3) * (cy1 - cy0 + 3)                  # and nothing else black


def test_a_flattened_page_keeps_nothing_of_what_it_held():
    def keys(pdf, pages):
        link_over((125, 696, 152, 708))(pdf, pages)
        page = pages[0].obj
        page["/Thumb"] = pdf.make_stream(b"thumbnail of the old page")
        page["/PieceInfo"] = Dictionary(App=Dictionary(Private=pikepdf.String("private data")))
        page["/AA"] = Dictionary(O=Dictionary(S=Name.JavaScript, JS=pikepdf.String("app.alert(1)")))
        page["/StructParents"] = 0
        page["/UserUnit"] = 2
    data = pdf_of(HELLO, keys=keys)
    pdf = pikepdf.open(io.BytesIO(data))
    flatten(pdf, 0, data, [WORLD])
    out = pikepdf.open(io.BytesIO(saved(pdf)))
    assert set(out.pages[0].obj.keys()) == {"/Type", "/Parent", "/MediaBox", "/CropBox", "/Rotate", "/Resources",
                                            "/Contents"}
    image = out.pages[0].obj.Resources.XObject.ExpungePage
    assert (int(image.Width), int(image.Height)) == (1275, 1650)                       # 150 to the inch
    whole = b"".join(o.read_bytes() if isinstance(o, pikepdf.Stream) else b"" for o in out.objects)
    assert b"thumbnail" not in whole and b"someone" not in saved(out)


# --- the whole round ---------------------------------------------------------------

def test_the_round_flattens_only_what_it_must_and_says_why():
    data = pdf_of(HELLO, b"BT /F1 10 Tf 100 700 Td 5 Tr (Hello World) Tj ET", HELLO)
    out, pages = redact_pages(data, {0: [WORLD], 1: [WORLD]}, words={0: ["World"], 1: ["World"]})
    assert (pages[0].flattened, pages[0].reasons, pages[0].removal.glyphs) == (False, [], 5)
    assert pages[1].flattened and pages[1].reasons == ["not removed: text used as a clipping shape"]
    assert 2 not in pages
    assert [text(out, i) for i in range(3)] == ["Hello", "", "Hello World"]


def test_the_round_flattens_a_page_a_check_fails(monkeypatch):
    real = verify.check_pages

    def strict(before, after, boxes, words=None, **kw):
        out = real(before, after, boxes, words, **kw)
        out[0].append("(b) made to fail")
        return out
    monkeypatch.setattr("pdf_expunge.flatten.check_pages", strict)
    out, pages = redact_pages(pdf_of(HELLO), {0: [WORLD]})
    assert pages[0].flattened and pages[0].reasons == ["(b) made to fail"] and pages[0].removal.glyphs == 5
    assert text(out) == ""


def test_the_round_with_no_box_changes_no_page():
    data = pdf_of(HELLO)
    out, pages = redact_pages(data, {})
    assert pages == {} and text(out) == "Hello World"
