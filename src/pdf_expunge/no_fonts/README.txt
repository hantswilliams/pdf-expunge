This folder holds no fonts, on purpose.

pdf_expunge.use_builtin_fonts() tells PDFium to look for fonts here and
nowhere else. Finding none, PDFium draws with the fonts built into it,
which are the same on every computer.
