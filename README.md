# pdf-expunge

Give pdf-expunge the page numbers and rectangles you want to redact. It takes
the text and image content in those areas out of the file, instead of only
drawing a black box over them, and then draws the black boxes. To remove a
drawing, cover all of it with one box. If you cover only part of it, or cover
it with several boxes, the original shape can stay in the file.

It also removes hidden information such as attachments and bookmarks. Visible
comments and form values can still appear on the page.

![The four steps: you mark boxes, the content under them is removed, two other PDF readers check the page, then black boxes are drawn and hidden data is removed. If a check fails, the page becomes a picture.](https://raw.githubusercontent.com/hantswilliams/pdf-expunge/main/docs/images/four-steps.svg)

**Alpha release.** Review the finished PDF before sharing it.

## In an AI workflow

A language model is good at finding what should be redacted: the names,
numbers and addresses in a document. It can't be trusted to remove them from
a PDF. pdf-expunge is the step that does the removing:

1. A model, or a detection tool, reads the PDF and decides what must go.
2. pdf-expunge removes it and checks each page. Given the values as
   `must_not_remain`, it raises an error if one can still be read.
3. The report and the error messages hold counts and page numbers, never text
   from the document, so they can go back to the model or into a log.

It runs on your own computer and makes no network connection. The model that
finds the values does read the document, so choose where that model runs.

[llms.txt](llms.txt) is a one-page guide written for models and agents: the
call, the coordinates, the errors and a safe order of steps.

## Install

You need Python 3.11 or later. With pip:

```
pip install "pdf-expunge==0.1.0a2"
```

With uv:

```
uv add "pdf-expunge==0.1.0a2"
```

Include the version number: pip and uv normally skip alpha releases. Version
0.0.1 can check a PDF for text but can't redact it.

## Redact

To see it work on a made-up letter first, open the
[starter notebook](examples/quickstart.ipynb).

```python
from pdf_expunge import redact

result = redact(
    "letter.pdf",
    boxes={1: [(72, 700, 180, 715)]},
    must_not_remain=["Jane Example"],
)
with open("letter-redacted.pdf", "xb") as file:
    file.write(result.pdf)

print(result.report.pages)            # by page: what was removed
print(result.report.picture_pages)    # pages that had to become pictures
print(result.report.hidden_summary)   # such as "2 bookmarks removed"; blank if none
```

`"xb"` stops with an error if the output file already exists. To run the
example again, use a new file name.

**`boxes`**: page numbers start at 1. Each rectangle is
`(left, bottom, right, top)` in PDF points, before any page rotation.

For a word from pdfplumber, on an unrotated page that starts at 0, 0, use:

```python
(word["x0"], page.height - word["bottom"], word["x1"], page.height - word["top"])
```

**`must_not_remain`**: words or phrases to look for on every page, including
pages you didn't mark. The search ignores case and spaces, so "Ann" also
matches "Joanne" and "Jan Newton". If it finds a match, `redact` raises
`StillReadableError` and returns no PDF. It can't read words that exist only
as pixels in an image, such as a scan with no text layer.

**`labels`**: optional text to write in white on a box, such as `[NAME]`:

```python
box = (72, 700, 180, 715)
result = redact("letter.pdf", boxes={1: [box]}, labels={1: [(box, "[NAME]")]})
```

Each label names one of that page's boxes. The text is made as large as fits
the box and reads upright on the page as it is displayed. A label that would
be smaller than 4 points is left out; `result.report.pages[1].labels_left_out`
counts those. Labels can't be given on the command line.

On the command line, where an existing file is never overwritten:

```
pdf-expunge redact letter.pdf letter-redacted.pdf \
    --box 1,72,700,180,715 --must-not-remain "Jane Example"
```

It exits with 0 when the new PDF was written, 1 when a word would still have
been readable, and 2 when it couldn't run.

## What it does

![A page beside its drawing instructions. The character codes for a name are removed from the instruction and a spacing number takes their place. A black box is drawn. Bookmarks, attachments and document properties are removed.](https://raw.githubusercontent.com/hantswilliams/pdf-expunge/main/docs/images/inside-the-file.svg)

The animation above is an illustration with made-up values. The steps, in the
order they run:

1. Comments and form values that show on a page are drawn into it. Notes,
   replies, attachments, bookmarks, scripts, outside links, document
   properties, signatures and the pictures' own metadata are removed.
   Redaction marks another program left unapplied are applied.
2. Text and image content under the boxes is removed, along with any drawing
   that one box covers whole. Black boxes are drawn.
3. Each page with a box is checked with PDFium and pdfminer. They look for
   text, images and annotations left under each box, and compare the text and
   appearance of the rest of the page before and after. Small differences in
   how the page is drawn are allowed. A drawing left under a box is not
   reported.
4. A page that can't be changed safely, or fails a check, becomes a picture
   of the original with the boxes black. The report says which and why.

## Limits

- It removes what is under the boxes. Finding what to box is up to you.
- `must_not_remain` misses a word split by a hyphen at the end of a line.
- A page that becomes a picture can't be searched or selected.
- A shape that no single box covers whole normally stays in the file, even if
  black boxes hide it.
- A PDF that needs a password is refused. One that opens freely but is locked
  against editing works, and comes out unlocked.
- Digital signatures are removed; changing the file would break them anyway.
- A label can hold Western European letters only. It is written in Helvetica,
  which has no Cyrillic, Greek, Hebrew, Arabic, Chinese, Japanese or Korean.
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
| `LabelError` | a label isn't on one of its page's boxes, is blank, has a character Helvetica lacks, or holds a `must_not_remain` word |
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

It reads page text only. It can search a scan's text layer, if there is one,
but not the picture itself. It doesn't read comments, form fields, attachments
or document properties. An empty result is not proof that a PDF is safe to
share.

## The same picture on every computer

A PDF often names a font, such as Helvetica, without carrying it. PDFium then
uses whatever font the computer has, so a page that becomes a picture can
look slightly different on a Mac, on Windows and on Linux. To get the same
picture everywhere, call this once when your program starts, before any PDF
is opened:

```python
import pdf_expunge

pdf_expunge.use_builtin_fonts()
assert pdf_expunge.draws_with_builtin_fonts()
```

PDFium then draws with the fonts built into it. Two things to know:

- It restarts PDFium. A PDF your program already has open with pypdfium2
  will break, so call it first.
- Text in Cyrillic, Greek, Hebrew, Arabic, Chinese, Japanese or Korean whose
  font isn't inside the PDF is drawn blank on a page that becomes a picture.
  PDFium has no built-in font for it.

Importing pdf-expunge never changes PDFium. Only this call does.

## Advanced: the steps inside `redact()`

`redact()` is the supported way to use pdf-expunge. A program that has to run
the steps itself, for example to read the pages between them, can take them
from `pdf_expunge.engine`. Its docstring lists the steps in order.

These names may change in any release before 1.0. Pin an exact version if you
use them; the changelog lists every change. Inside the engine, pages are
counted from 0, and a label comes with its font size.

## How it compares

Other Python tools also remove content for real, not just cover it. This
table was put together in January 2027 from each project's own documentation.
We haven't run them side by side, and corrections are welcome.

| | Licence | Under a box | Hidden data | Checks its own work |
|---|---|---|---|---|
| **pdf-expunge** | Apache-2.0 | removes text, image pixels and covered drawings | removed in the same call, then looked for again | two readers, PDFium and pdfminer, on every page with a box; a page that fails becomes a picture |
| [PyMuPDF](https://pymupdf.readthedocs.io/) | AGPL-3.0, or a paid licence | removes text, image pixels and drawings | a separate call, `scrub()` | none built in |
| [pdfwords](https://pypi.org/project/pdfwords/) | Apache-2.0 | removes text, image pixels and drawings | a separate call, `scrub()` | reads the page again with PDFium; an error if a character is left |
| [pdf-redactor](https://github.com/JoshData/pdf-redactor) | CC0 | replaces text that matches a pattern; images stay | document properties and XMP | none built in |

How to choose:

- **PyMuPDF** is the oldest and most widely used, and does far more than
  redact. Its licence is the AGPL unless you buy one, which rules it out for
  some projects.
- **pdfwords** is the closest to pdf-expunge in licence and method. It also
  extracts, searches and inserts text, and it follows PyMuPDF's method names.
- **pdf-expunge** does one job. What sets it apart: hidden data is removed by
  default and looked for again at the end; each page is checked by two
  readers that share no code; a page that can't be changed safely becomes a
  picture, not an error; `must_not_remain` is looked for on every page; and
  no report or error message holds text from the document. It has no AGPL or
  GPL dependency.

What pdf-expunge doesn't do: find the text to box, read scans (OCR), or write
labels outside Western European letters. The tools above that search for text
can be used to find the boxes.

Outside Python, [Stirling-PDF](https://github.com/Stirling-Tools/Stirling-PDF)
is an application with a redaction tool, and
[EmbedPDF](https://github.com/embedpdf/runtime) redacts in the browser.

## Where the method comes from

The way text and pictures are removed is adapted from
[EmbedPDF](https://github.com/embedpdf/runtime) (Apache-2.0), rewritten in
Python. The rules about when a page must not be changed follow
[JPDFium](https://github.com/Stirling-Tools/JPDFium) (MIT). See
[THIRD_PARTY_LICENSES](THIRD_PARTY_LICENSES).

## Licence

Apache-2.0
