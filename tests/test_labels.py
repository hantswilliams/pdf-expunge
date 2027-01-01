"""Labels: text written in white on a box's black cover, such as "[NAME]"."""
from __future__ import annotations

import io

import numpy as np
import pikepdf
import pytest
from test_redact import CLIPPING
from test_verify import HELLO, WORLD, drawn, pdf_of, text

from pdf_expunge import LabelError, PdfExpungeError, redact
from pdf_expunge.engine import label_width, redact_pages, save_bytes, write_covers, write_labels
from pdf_expunge.flatten import _as_shown

SCALE = 4                               # pixels to a point, when a label's place is measured
BLANK = (300.0, 400.0, 380.0, 420.0)    # a box where the made-up page has nothing


def turned(data: bytes, rotate: int = 0, unit: float | None = None) -> bytes:
    """`data` with its first page turned, or given a /UserUnit."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        if rotate:
            pdf.pages[0].obj["/Rotate"] = rotate
        if unit:
            pdf.pages[0].obj["/UserUnit"] = unit
        return save_bytes(pdf)


def shown(original: bytes, redacted: bytes, box) -> np.ndarray:
    """The pixels of `box` (user space of `original`'s first page) on the
    redacted page as displayed, a little inside its edges. True where light."""
    x0, y0, x1, y1 = _as_shown(original, 0, [box])[0]
    pixels = drawn(redacted, 0, SCALE)
    top, bottom = pixels.shape[0] - round(y1 * SCALE), pixels.shape[0] - round(y0 * SCALE)
    return pixels[top + 2:bottom - 2, round(x0 * SCALE) + 2:round(x1 * SCALE) - 2] > 128


def off_centre(light: np.ndarray) -> tuple[float, float]:
    """How far the middle of the light pixels is from the middle of the box, in points."""
    rows, columns = np.nonzero(light)
    return (abs((columns.min() + columns.max()) / 2 - light.shape[1] / 2) / SCALE,
            abs((rows.min() + rows.max()) / 2 - light.shape[0] / 2) / SCALE)


# --- what a label is ------------------------------------------------------------------

@pytest.mark.parametrize("content", [HELLO, CLIPPING], ids=["a page that keeps its text", "a page that becomes a picture"])
def test_a_label_is_written_on_its_box_and_the_report_counts_it(content):
    data = pdf_of(content)
    result = redact(data, {1: [WORLD]}, ["World"], labels={1: [(WORLD, "[NAME]")]})
    page = result.report.pages[1]
    assert page.became_picture == (content is CLIPPING) and page.labels == 1 and page.labels_left_out == 0
    assert text(result.pdf) == ("[NAME]" if page.became_picture else "Hello [NAME]")
    light = shown(data, result.pdf, WORLD)
    assert 0.02 < light.mean() < 0.5        # white letters, on black


@pytest.mark.parametrize("label", ["[NAME]", "[X]", "[DATE OF BIRTH]"])
@pytest.mark.parametrize("content", [HELLO, CLIPPING], ids=["text", "picture"])
def test_a_label_is_in_the_middle_of_its_box(content, label):
    data = pdf_of(content)
    result = redact(data, {1: [BLANK]}, labels={1: [(BLANK, label)]})
    across, down = off_centre(shown(data, result.pdf, BLANK))
    assert across < 1.0 and down < 1.5


@pytest.mark.parametrize("rotate", [90, 180, 270])
@pytest.mark.parametrize("content", [HELLO, CLIPPING], ids=["text", "picture"])
def test_a_label_reads_upright_on_a_turned_page(content, rotate):
    upright_data = pdf_of(content)
    upright = shown(upright_data, redact(upright_data, {1: [BLANK]}, labels={1: [(BLANK, "[NAME]")]}).pdf, BLANK)
    # a box that is shown as wide and as high as BLANK once the page is turned
    box = BLANK if rotate == 180 else (300.0, 400.0, 320.0, 480.0)
    data = turned(pdf_of(content), rotate)
    result = redact(data, {1: [box]}, labels={1: [(box, "[NAME]")]})
    assert result.report.pages[1].labels == 1
    light = shown(data, result.pdf, box)
    assert light.shape == upright.shape
    same, upside_down = (light == upright).mean(), (light[::-1, ::-1] == upright).mean()
    assert same > 0.93 and same > upside_down + 0.05


@pytest.mark.parametrize("content", [HELLO, CLIPPING], ids=["text", "picture"])
def test_a_label_fits_its_box_on_a_page_with_a_user_unit(content):
    data = turned(pdf_of(content), unit=2.0)
    result = redact(data, {1: [BLANK]}, labels={1: [(BLANK, "[NAME]")]})
    light = shown(data, result.pdf, BLANK)
    across, down = off_centre(light)
    rows, columns = np.nonzero(light)
    assert across < 1.0 and down < 1.5
    assert (rows.max() - rows.min()) / SCALE < 0.75 * (BLANK[3] - BLANK[1])
    assert (columns.max() - columns.min()) / SCALE < BLANK[2] - BLANK[0]


def test_a_label_too_long_for_its_box_is_left_out_and_counted():
    small = (300.0, 400.0, 310.0, 410.0)
    result = redact(pdf_of(HELLO), {1: [small, WORLD]},
                    labels={1: [(small, "[A LABEL FAR TOO LONG]"), (WORLD, "[NAME]")]})
    page = result.report.pages[1]
    assert page.labels == 1 and page.labels_left_out == 1
    assert text(result.pdf) == "Hello [NAME]"


def test_accents_and_the_euro_are_written():
    result = redact(pdf_of(HELLO), {1: [BLANK]}, labels={1: [(BLANK, "[Señor, 5 €]")]})
    assert "[Señor, 5 €]" in text(result.pdf)


def test_a_page_whose_resources_are_inherited_keeps_its_text_beside_the_label():
    def inherit(pdf, pages):
        pdf.Root.Pages["/Resources"] = pages[0].obj["/Resources"]
        for page in pages:
            del page.obj["/Resources"]
    result = redact(pdf_of(HELLO, HELLO, keys=inherit), {1: [WORLD]}, labels={1: [(WORLD, "[NAME]")]})
    assert text(result.pdf, 0) == "Hello [NAME]" and text(result.pdf, 1) == "Hello World"


def test_the_same_file_and_labels_give_the_same_bytes():
    data = pdf_of(HELLO, CLIPPING)
    boxes, labels = {1: [WORLD], 2: [WORLD]}, {1: [(WORLD, "[NAME]")], 2: [(WORLD, "[NAME]")]}
    assert redact(data, boxes, labels=labels).pdf == redact(data, boxes, labels=labels).pdf


def test_no_labels_changes_nothing():
    data = pdf_of(HELLO, CLIPPING)
    boxes = {1: [WORLD], 2: [WORLD]}
    assert redact(data, boxes).pdf == redact(data, boxes, labels={}).pdf == redact(data, boxes, labels=None).pdf
    assert redact(data, boxes).report.pages[1].labels == 0


# --- what is refused ------------------------------------------------------------------

@pytest.mark.parametrize("labels", [
    {1: [(BLANK, "[NAME]")]},                       # not one of the page's boxes
    {2: [(WORLD, "[NAME]")]},                       # a page with no box
    {1: [(WORLD, "[NAME]"), (WORLD, "[NAME]")]},    # two on one box
    {1: [(WORLD, "  ")]},
    {1: [(WORLD, None)]},
    {1: [(WORLD, "[Имя]")]},                        # Helvetica has no Cyrillic
    {1: [(WORLD, "[名前]")]},
    {1: [(WORLD, "two\nlines")]},
    {1: [WORLD]},                                   # no text
    {1: [("here", "[NAME]")]},
], ids=repr)
def test_a_label_that_cannot_be_meant_is_refused(labels):
    with pytest.raises(LabelError) as error:
        redact(pdf_of(HELLO, HELLO), {1: [WORLD]}, labels=labels)
    assert isinstance(error.value, (PdfExpungeError, ValueError))
    assert "page" in str(error.value) and "NAME" not in str(error.value) and "Имя" not in str(error.value)


@pytest.mark.parametrize("label", ["Jane Example", "[jane  EXAMPLE]", "Mrs JaneExample, patient"])
def test_a_label_with_a_word_that_must_not_remain_is_refused_and_not_quoted(label):
    with pytest.raises(LabelError) as error:
        redact(pdf_of(HELLO), {1: [WORLD]}, ["Jane Example"], labels={1: [(WORLD, label)]})
    assert "jane" not in str(error.value).lower()


def test_labels_must_be_a_dict():
    with pytest.raises(TypeError):
        redact(pdf_of(HELLO), {1: [WORLD]}, labels=[(WORLD, "[NAME]")])


# --- the engine's labels: the size and the fit are the caller's ------------------------

def test_a_labels_width_is_helveticas():
    assert label_width("Hello", 10) == pytest.approx(22.78)      # 722 + 556 + 222 + 222 + 556
    assert label_width("€ ", 10) == pytest.approx(5.56 + 2.78)
    assert label_width("名", 10) == label_width("?", 10)


def test_the_engine_writes_a_question_mark_for_a_character_helvetica_lacks():
    with pikepdf.open(io.BytesIO(pdf_of(HELLO))) as pdf:
        write_covers(pdf, pdf.pages[0], [BLANK])
        assert write_labels(pdf, pdf.pages[0], [(BLANK, "[名]", 10.0, 0)]) == ["[名]"]
        assert write_labels(pdf, pdf.pages[0], []) == []
        assert text(save_bytes(pdf)) == "Hello World\n[?]"


def test_redact_pages_writes_labels_on_a_picture_and_none_on_a_page_it_cannot_place():
    data = pdf_of(CLIPPING, CLIPPING)
    labels = {0: [(WORLD, "[NAME]", 8.0, 0)], 1: [(WORLD, "[NAME]", 8.0, 0)]}
    out, results = redact_pages(data, {0: [WORLD], 1: [WORLD]}, labels=labels,
                                whole_pages={1: (0.0, 0.0, 500.0, 500.0)})      # not where page 2 is
    assert results[0].flattened and results[0].labels == ["[NAME]"] and text(out, 0) == "[NAME]"
    assert results[1].flattened and results[1].labels == [] and text(out, 1) == ""
