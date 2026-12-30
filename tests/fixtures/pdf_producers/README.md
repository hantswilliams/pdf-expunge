# The same page from several programs

Each PDF here is `source.html`, a made-up letter with nobody real in it,
saved as a PDF by one program. `tests/test_producers.py` runs every
PDF in this folder through the redactor, its checks and the fallback.

| File | Made with | How |
|---|---|---|
| `chrome.pdf` | Chrome 158, headless | `--headless --no-pdf-header-footer --print-to-pdf=chrome.pdf source.html` |
| `ocrmypdf.pdf` | OCRmyPDF 17.14.2, Tesseract | `chrome.pdf` drawn at 200 to the inch as a grey picture, then `ocrmypdf --image-dpi 200 --output-type pdf` |
| `word.pdf` | Microsoft Word | to make: open `source.html` in Word, File > Save As > PDF |
| `googledocs.pdf` | Google Docs | to make: upload `source.html` to Drive, open with Google Docs, File > Download > PDF |
| `libreoffice.pdf` | LibreOffice Writer | to make: open `source.html` in Writer, File > Export as PDF |

A new file needs no change to the test: it picks up every `.pdf` here.
Keep the text of the page as it is, so the test finds the same words.
