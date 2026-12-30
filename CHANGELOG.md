# Changelog

## 0.1.0a1 (not released yet)

- `redact()` and `pdf-expunge redact`: take text, pictures and drawings under
  boxes, and the data a PDF keeps off its pages, out of a PDF.
- `still_readable()` also finds text outside a page's visible area, and
  accented letters however they are stored.
- `still_readable()` raises `UnreadablePdfError` or `PasswordNeededError` for
  a PDF it can't read, instead of pypdfium2's `PdfiumError`.

## 0.0.1

- `still_readable()` and `pdf-expunge check`: find words that can still be
  read in a PDF's text.
