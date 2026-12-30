# pdf-expunge

Redacts PDFs properly: it takes the words, pictures and drawings under your
boxes out of the file, instead of drawing a black box over them. It also
takes out what a PDF keeps off its pages, such as comments, bookmarks and
attachments.

**Status: alpha.** Look over the result before you share it.

```
uv add "pdf-expunge==0.1.0a1"      # or: pip install "pdf-expunge==0.1.0a1"
```

Without the version you get 0.0.1, which only checks and removes nothing.

## Redact

```python
from pdf_expunge import redact

result = redact(
    "letter.pdf",
    boxes={1: [(72, 700, 180, 715)]},
    must_not_remain=["Jane Example"],
)
with open("letter-redacted.pdf", "wb") as file:
    file.write(result.pdf)

result.report.pages            # by page: what was removed
result.report.picture_pages    # pages that had to become pictures
result.report.hidden_summary   # "2 bookmarks removed, 1 comment flattened"
```

- **`boxes`** are `(x0, y0, x1, y1)` by page number, from 1. They are in
  points from the page's bottom left, before any rotation: a PDF's own
  coordinates. For a word from pdfplumber on an unrotated page that starts
  at 0, 0, that is `(x0, page.height - bottom, x1, page.height - top)`.
- **`must_not_remain`** is a safety net. If any of these words can still be
  read on any page, boxed or not, you get an error and no PDF.

On the command line, where an existing file is never overwritten:

```
pdf-expunge redact letter.pdf letter-redacted.pdf \
    --box 1,72,700,180,715 --must-not-remain "Jane Example"
```

It exits with 0 when the new PDF was written, 1 when a word would still have
been readable, and 2 when it couldn't run.

## What it does

1. Comments and form values that show on a page are drawn into it. Notes,
   replies, attachments, bookmarks, scripts, outside links, document
   properties, signatures and the pictures' own metadata are removed.
   Redaction marks another program left unapplied are applied.
2. The text, pictures and drawings under the boxes are removed, and black
   boxes are drawn.
3. Each page with a box is compared with the original by two other readers,
   PDFium and pdfminer: nothing may be left under a box, and nothing outside
   the boxes may have changed.
4. A page that can't be changed safely, or fails a check, becomes a picture
   of the original with the boxes black. The report says which and why.

## Limits

- It removes what is under the boxes. Finding what to box is up to you.
- `must_not_remain` reads text. It can't see words inside a scan or a
  picture, and it misses a word split by a hyphen at the end of a line.
- A page that becomes a picture can't be searched or selected.
- A shape only partly under a box stays in the file, hidden by the box.
- A PDF that needs a password is refused. One that opens freely but is locked
  against editing works, and comes out unlocked.
- Digital signatures are removed; changing the file would break them anyway.
- Don't call it from several threads at once, because PDFium isn't safe to use
  that way. Use separate processes.

## Errors

Every problem with a PDF is a `PdfExpungeError`, and its message never holds
text from the document. A file that can't be opened from disk is the usual
`OSError`.

| Error | When |
|---|---|
| `StillReadableError` | a `must_not_remain` word is still there; `.pages` says where |
| `BoxError` | a box is empty, off its page, or on a page that doesn't exist |
| `PasswordNeededError` | the PDF needs a password |
| `HiddenDataError` | some hidden data couldn't be removed |
| `UnreadablePdfError` | not a PDF, or too damaged |

## Check a PDF someone else redacted

```
pdf-expunge check redacted.pdf "Jane Example" 12345
```

```python
from pdf_expunge import still_readable

still_readable("redacted.pdf", ["Jane Example"])   # {1: ["Jane Example"]}
```

The keys are page numbers. The command exits with 0 when nothing was found,
1 when something was, and 2 when the check couldn't run.

It reads page text only: not pictures (so it finds nothing in a scan),
comments, form fields, attachments or document properties. An empty result is
not proof that a PDF is safe to share.

## Where the method comes from

The way text and pictures are removed is adapted from
[EmbedPDF](https://github.com/embedpdf/runtime) (Apache-2.0), rewritten in
Python. The rules about when a page must not be changed follow
[JPDFium](https://github.com/Stirling-Tools/JPDFium) (MIT). See
[THIRD_PARTY_LICENSES](THIRD_PARTY_LICENSES).

## Licence

Apache-2.0
