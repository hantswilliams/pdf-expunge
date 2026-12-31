"""A page's size may be its own or set once for the whole file, in the page
tree. PDFium answers US Letter for a size it is asked for and that the page
only inherits; the picture check must not rely on that answer."""
import io

import pdfplumber
import pikepdf
import pytest
from pikepdf import Array, Name
from test_verify import pdf_of

from pdf_expunge.flatten import redact_pages

SIZES = {"Letter": (612, 792), "A4": (595.28, 841.89), "A3": (841.89, 1190.55), "Legal": (612, 1008), "A5": (419.53, 595.28)}


def sized(size, *, crop=None, rotate=0, inherited=True, start=(0, 0)) -> bytes:
    """Two words near the top of the page, "World" the second."""
    x, y = start[0] + 80, start[1] + size[1] - 100
    data = pdf_of(b"BT /F1 12 Tf %f %f Td (Hello) Tj 60 0 Td (World) Tj ET" % (x, y))
    with pikepdf.open(io.BytesIO(data)) as pdf:
        page, tree = pdf.pages[0].obj, pdf.Root.Pages
        for key in ("/MediaBox", "/CropBox", "/Rotate"):
            if key in page:
                del page[key]
        holder = tree if inherited else page
        holder[Name.MediaBox] = Array([start[0], start[1], start[0] + size[0], start[1] + size[1]])
        if crop:
            holder[Name.CropBox] = Array(list(crop))
        if rotate:
            holder[Name.Rotate] = rotate
        out = io.BytesIO()
        pdf.save(out)
    return out.getvalue()


def keeps_its_text(data: bytes, size, start=(0, 0)) -> None:
    x, y = start[0] + 140, start[1] + size[1] - 100
    out, pages = redact_pages(data, {0: [(x - 1, y - 3, x + 40, y + 11)]})
    assert pages[0].reasons == [] and not pages[0].flattened
    with pdfplumber.open(io.BytesIO(out)) as pdf:
        text = "".join(c["text"] for c in pdf.pages[0].chars)
    assert text == "Hello"


@pytest.mark.parametrize("inherited", [True, False], ids=["inherited", "its own"])
@pytest.mark.parametrize("name", SIZES)
def test_a_page_of_this_size_keeps_its_text(name, inherited):
    keeps_its_text(sized(SIZES[name], inherited=inherited), SIZES[name])


@pytest.mark.parametrize("inherited", [True, False], ids=["inherited", "its own"])
@pytest.mark.parametrize("rotate", [90, 180, 270])
def test_a_turned_page_keeps_its_text(rotate, inherited):
    keeps_its_text(sized(SIZES["A4"], rotate=rotate, inherited=inherited), SIZES["A4"])


@pytest.mark.parametrize("inherited", [True, False], ids=["inherited", "its own"])
@pytest.mark.parametrize("crop", [(40, 60, 500, 800), (-50, -50, 2000, 2000)], ids=["cropped", "crop larger than the page"])
def test_a_cropped_page_keeps_its_text(crop, inherited):
    keeps_its_text(sized(SIZES["A4"], crop=crop, inherited=inherited), SIZES["A4"])


@pytest.mark.parametrize("inherited", [True, False], ids=["inherited", "its own"])
def test_a_page_that_does_not_start_at_zero_keeps_its_text(inherited):
    keeps_its_text(sized(SIZES["A4"], start=(-100, 250), inherited=inherited), SIZES["A4"], start=(-100, 250))
