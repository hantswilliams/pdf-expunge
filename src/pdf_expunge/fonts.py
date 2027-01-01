"""PDFium drawing with the fonts built into it, and none of the computer's.

A PDF need not carry its fonts. Text in Helvetica, Times or Arial often only
names the font, and PDFium then takes whatever the computer has. The same
page is then drawn a little differently on a Mac, on Windows and on Linux,
and so is the picture of a page that becomes one.

`use_builtin_fonts` gives PDFium one folder to look for fonts in, which
holds none. PDFium falls back to the substitutes built into it for the
standard fonts: the same on every computer.

What that costs: text outside Latin letters whose font is not in the PDF
(Cyrillic, Greek, Hebrew, Arabic, Chinese, Japanese, Korean) has no built-in
substitute, and is drawn blank on a page that becomes a picture.

Nothing here runs unless it is called: importing pdf-expunge leaves PDFium
as the program started it.
"""
from __future__ import annotations

import ctypes
import io
import os
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
from pikepdf import Dictionary, Name
from pypdfium2 import raw

NO_FONTS = Path(__file__).resolve().parent / "no_fonts"

# kept for as long as PDFium runs: it holds the pointers it was given
_started: tuple | None = None


def use_builtin_fonts() -> None:
    """Make PDFium draw with its built-in fonts from now on, in this process.

    Call it once, when the program starts, before any PDF is opened: it
    shuts PDFium down and starts it again, and a PDF that pypdfium2 has open
    across that is broken. Calling it again does nothing."""
    global _started
    if _started is not None:
        return
    folder = ctypes.create_string_buffer(os.fsencode(str(NO_FONTS)))
    folders = (ctypes.POINTER(ctypes.c_char) * 2)()        # the list ends with a null
    folders[0] = ctypes.cast(folder, ctypes.POINTER(ctypes.c_char))
    # as pypdfium2 starts PDFium, but for the folders
    config = raw.FPDF_LIBRARY_CONFIG(version=2, m_pUserFontPaths=folders, m_pIsolate=None, m_v8EmbedderSlot=0)
    raw.FPDF_DestroyLibrary()
    raw.FPDF_InitLibraryWithConfig(config)
    _started = (folder, folders, config)


def draws_with_builtin_fonts() -> bool:
    """Whether PDFium, as it runs now, draws Helvetica that is not in a PDF
    with a font built into it. PDFium's own note says a platform may ignore
    the setting, so a program can check after `use_builtin_fonts`.

    How: the font PDFium loaded for such text is read back, and looked for
    inside PDFium's own library file, where the built-in fonts are. False
    also when that file cannot be found, so True is the only sure answer."""
    try:
        loaded = _loaded_helvetica()
        library = _pdfium_library()
    except Exception:
        return False
    return bool(loaded) and library is not None and loaded in library.read_bytes()


def _loaded_helvetica() -> bytes:
    """The font file PDFium uses for Helvetica text in a PDF without the font."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 80))
    font = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica,
                                        Encoding=Name.WinAnsiEncoding))
    page.obj.Resources = Dictionary(Font=Dictionary(F1=font))
    page.obj.Contents = pdf.make_stream(b"BT /F1 24 Tf 20 30 Td (Sample) Tj ET")
    buffer = io.BytesIO()
    pdf.save(buffer)
    pdf.close()

    doc = pdfium.PdfDocument(buffer.getvalue())
    try:
        page = doc[0]
        loaded = b""
        for page_object in page.get_objects():
            if page_object.type != raw.FPDF_PAGEOBJ_TEXT:
                continue
            font = raw.FPDFTextObj_GetFont(page_object.raw)
            length = ctypes.c_size_t()
            raw.FPDFFont_GetFontData(font, None, 0, ctypes.byref(length))
            data = (ctypes.c_uint8 * length.value)()
            raw.FPDFFont_GetFontData(font, data, length.value, ctypes.byref(length))
            loaded = bytes(data)
        page.close()
        return loaded
    finally:
        doc.close()


def _pdfium_library() -> Path | None:
    """PDFium's library file, as pypdfium2 ships it."""
    import pypdfium2_raw
    folder = Path(pypdfium2_raw.__file__).resolve().parent
    for path in sorted(folder.iterdir()):
        if path.suffix in (".dylib", ".so", ".dll") and "pdfium" in path.name.lower():
            return path
    return None
