"""Which words can still be read in a PDF's text, black boxes or not."""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterable

import pypdfium2 as pdfium
from pypdfium2 import raw

from .errors import PasswordNeededError, UnreadablePdfError


def plain(text: str) -> str:
    """Lower case, accents written one way, without spaces or line breaks."""
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def wanted_words(words: Iterable[str]) -> dict[str, str]:
    """Each word and its plain form."""
    if isinstance(words, (str, bytes)):
        raise TypeError("words must be a list of strings, not one string")
    wanted = {word: plain(word) for word in words}
    if not all(wanted.values()):
        raise ValueError("a word to look for is blank")
    return wanted


def still_readable(pdf: str | os.PathLike[str] | bytes, words: Iterable[str]) -> dict[int, list[str]]:
    """The `words` found in the text of each page, by page number from 1.

    Case, spaces and line breaks are ignored, so a short word can also match
    inside a longer one. Only page text is read: not pictures (a scan has no
    text), comments, form fields, attachments or document properties. An
    empty result is not proof that a PDF is safe to share.
    """
    wanted = wanted_words(words)
    if not wanted:
        raise ValueError("give at least one word")

    found: dict[int, list[str]] = {}
    try:
        with pdfium.PdfDocument(pdf) as document:
            for number in range(len(document)):
                # the whole text, not only what is inside the page's edges
                text = plain(document[number].get_textpage().get_text_range())
                hits = [word for word, form in wanted.items() if form in text]
                if hits:
                    found[number + 1] = hits
    except pdfium.PdfiumError as error:
        if getattr(error, "err_code", None) == raw.FPDF_ERR_PASSWORD:
            raise PasswordNeededError("the PDF needs a password") from None
        raise UnreadablePdfError("the PDF could not be read") from None
    return found
