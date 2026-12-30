"""Which words can still be read in a PDF's text, black boxes or not."""

from __future__ import annotations

import os
from collections.abc import Iterable

import pypdfium2 as pdfium


def _plain(text: str) -> str:
    """Lower case, without spaces or line breaks."""
    return "".join(text.casefold().split())


def still_readable(pdf: str | os.PathLike[str] | bytes, words: Iterable[str]) -> dict[int, list[str]]:
    """The `words` found in the text of each page, by page number from 1.

    Case, spaces and line breaks are ignored, so a short word can also match
    inside a longer one. Only page text is read: not pictures (a scan has no
    text), comments, form fields, attachments or document properties. An
    empty result is not proof that a PDF is safe to share.
    """
    if isinstance(words, str):
        raise TypeError("words must be a list of strings, not one string")
    wanted = {word: _plain(word) for word in words}
    if not wanted or not all(wanted.values()):
        raise ValueError("give at least one word, and no blank ones")

    found: dict[int, list[str]] = {}
    with pdfium.PdfDocument(pdf) as document:
        for number in range(len(document)):
            text = _plain(document[number].get_textpage().get_text_bounded())
            hits = [word for word, plain in wanted.items() if plain in text]
            if hits:
                found[number + 1] = hits
    return found
