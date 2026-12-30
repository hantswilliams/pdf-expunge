# pdf-expunge

Tools for redacting PDFs properly: taking words out of the file, not drawing
a black box over them.

**Status: pre-alpha. This release does not redact anything yet.** It only
checks a PDF for words that should be gone. Removal is planned next.

```
uv add pdf-expunge      # or: pip install pdf-expunge
```

## Check a redacted PDF

```
pdf-expunge check redacted.pdf "Jane Example" 12345
```

```python
from pdf_expunge import still_readable

still_readable("redacted.pdf", ["Jane Example"])   # {1: ["Jane Example"]}
```

The keys are page numbers. The command exits with 0 when nothing was found,
1 when something was, and 2 when the check couldn't run.

## What the check doesn't see

It reads page text only. It doesn't read pictures (so it finds nothing in a
scan), comments, form fields, attachments or document properties. An empty
result is not proof that a PDF is safe to share.

## Licence

Apache-2.0
