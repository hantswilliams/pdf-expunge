# Changelog

## 0.1.0a2 (2027-01-01)

Everything here is an addition. A call that uses none of it gives the same
PDF as 0.1.0a1.

- `redact(labels=...)`: text written in white on a box, such as `[NAME]`.
  A page's report has two new counts, `labels` and `labels_left_out`.
- `LabelError`, for a label that can't be written as asked.
- `use_builtin_fonts()` makes PDFium draw with the fonts built into it, so a
  page that becomes a picture looks the same on every computer.
  `draws_with_builtin_fonts()` says whether it does.
- `pdf_expunge.engine`: the steps inside `redact()`, for programs that run
  them one by one. Advanced, and may change before 1.0.

## 0.1.0a1 (2026-12-31)

- `redact()` and `pdf-expunge redact`: take text, pictures and drawings under
  boxes, and the data a PDF keeps off its pages, out of a PDF.
- `still_readable()` also finds text outside a page's visible area, and
  accented letters however they are stored.
- `still_readable()` raises `UnreadablePdfError` or `PasswordNeededError` for
  a PDF it can't read, instead of pypdfium2's `PdfiumError`.

## 0.0.1

- `still_readable()` and `pdf-expunge check`: find words that can still be
  read in a PDF's text.
