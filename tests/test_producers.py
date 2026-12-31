"""The same made-up page as saved by several programs
(tests/fixtures/pdf_producers), each through the whole round of
`pdf_expunge.flatten.redact_pages`: the applicant's name and telephone
number go, the page keeps its text and passes every check.
"""
from __future__ import annotations

import io
from pathlib import Path

import pdfplumber
import pytest

from pdf_expunge.flatten import redact_pages

FOLDER = Path(__file__).parent / "fixtures" / "pdf_producers"
GOES = ("Marisol", "Reyes", "0147")          # in a word: the word goes (the address in small letters stays)
STAYS = ("Harbourview", "Lindqvist", "Autumn")


def words_to_go(data: bytes) -> list[tuple]:
    """A box in PDF user space over every word that holds one of GOES."""
    with pdfplumber.open(io.BytesIO(data)) as doc:
        page = doc.pages[0]
        assert not page.rotation and page.bbox[:2] == (0, 0)
        return [(w["x0"], page.height - w["bottom"], w["x1"], page.height - w["top"])
                for w in page.extract_words() if any(g in w["text"] for g in GOES)]


def read(data: bytes) -> str:
    with pdfplumber.open(io.BytesIO(data)) as doc:
        return doc.pages[0].extract_text() or ""


@pytest.mark.parametrize("path", sorted(FOLDER.glob("*.pdf")), ids=lambda p: p.stem)
def test_a_page_from_this_program_keeps_its_text_and_loses_the_name(path):
    data = path.read_bytes()
    boxes = words_to_go(data)
    assert len(boxes) >= 5                   # the name three times, the telephone number once
    out, pages = redact_pages(data, {0: boxes}, words={0: ["Reyes", "0147"]})
    r = pages[0]
    assert r.reasons == [] and not r.flattened and r.removal.glyphs
    after = read(out)
    assert not any(g in after for g in GOES)
    assert all(s in after for s in STAYS)
