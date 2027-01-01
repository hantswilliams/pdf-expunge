"""What can go wrong. No message holds text from the document."""
from __future__ import annotations

from collections.abc import Iterable


class PdfExpungeError(Exception):
    """Every error this package raises about a PDF. No PDF is returned with one."""


class UnreadablePdfError(PdfExpungeError):
    """The file is not a PDF, or is too damaged to work on."""


class PasswordNeededError(PdfExpungeError):
    """The PDF does not open without a password."""


class BoxError(PdfExpungeError, ValueError):
    """A box is on a page that does not exist, is empty, or is off its page."""


class LabelError(PdfExpungeError, ValueError):
    """A label is not on one of its page's boxes, is blank, has a character
    Helvetica cannot show, or holds a word that must not remain."""


class HiddenDataError(PdfExpungeError):
    """Data the PDF keeps off its pages could not all be taken out."""


class StillReadableError(PdfExpungeError):
    """Words that must not remain are still on `pages` (from 1). They are not
    under a box, or are drawn a second time somewhere else."""

    def __init__(self, pages: Iterable[int]):
        self.pages = sorted(pages)
        super().__init__("words that must not remain can still be read on page(s) "
                         + ", ".join(map(str, self.pages)))
