"""PDFium's built-in fonts: asked for by one call, never by importing."""
from __future__ import annotations

import subprocess
import sys

import pdf_expunge
from pdf_expunge import fonts

# run in a process of its own: the setting lasts for as long as the process does
STARTUP = """
import io
import pikepdf, pypdfium2
import pdf_expunge
from pdf_expunge import fonts

assert fonts._started is None, "importing pdf-expunge changed PDFium"
pdf_expunge.use_builtin_fonts()
assert pdf_expunge.draws_with_builtin_fonts(), "PDFium did not take its built-in fonts"
started = fonts._started
pdf_expunge.use_builtin_fonts()
assert fonts._started is started, "a second call started PDFium again"

# redaction still works, on a page that keeps its text and on one that becomes a picture
pdf = pikepdf.new()
font = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
                                            BaseFont=pikepdf.Name.Helvetica))
for content in (b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET", b"BT /F1 10 Tf 100 700 Td 5 Tr (Hello World) Tj ET"):
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.obj.Contents = pdf.make_stream(content)
buffer = io.BytesIO()
pdf.save(buffer)
box = (127.5, 695, 160, 712)
result = pdf_expunge.redact(buffer.getvalue(), {1: [box], 2: [box]}, ["World"], labels={2: [(box, "[NAME]")]})
assert result.report.picture_pages == [2]
document = pypdfium2.PdfDocument(result.pdf)
assert document[0].get_textpage().get_text_range().strip() == "Hello"
assert document[1].get_textpage().get_text_range().strip() == "[NAME]"
print("ok")
"""


def test_built_in_fonts_are_used_once_asked_for_and_redaction_still_works():
    run = subprocess.run([sys.executable, "-c", STARTUP], check=False, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0 and run.stdout.strip() == "ok", run.stderr


def test_importing_the_package_leaves_pdfium_as_it_was():
    assert fonts._started is None
    assert {"use_builtin_fonts", "draws_with_builtin_fonts"} <= set(pdf_expunge.__all__)


def test_the_folder_pdfium_is_given_holds_no_fonts():
    assert fonts.NO_FONTS.is_dir()
    assert [path.name for path in fonts.NO_FONTS.iterdir()] == ["README.txt"]
