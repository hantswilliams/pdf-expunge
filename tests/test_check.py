import pytest
from fpdf import FPDF

from pdf_expunge import still_readable
from pdf_expunge.cli import main


@pytest.fixture
def covered() -> bytes:
    """Page 1 has a name under a black box; page 2 doesn't have the name."""
    pdf = FPDF()
    pdf.set_font("Helvetica", size=12)
    pdf.add_page()
    pdf.text(20, 20, "Student: Jane Example")
    pdf.rect(18, 14, 80, 10, style="F")
    pdf.add_page()
    pdf.text(20, 20, "Nothing here")
    return bytes(pdf.output())


def test_a_black_box_hides_nothing(covered):
    assert still_readable(covered, ["Jane Example", "Smith"]) == {1: ["Jane Example"]}


def test_case_and_spaces_are_ignored(covered):
    assert still_readable(covered, ["JANEEXAMPLE"]) == {1: ["JANEEXAMPLE"]}


@pytest.mark.parametrize("words", [[], [""], ["Jane", "  "]])
def test_blank_words_are_refused(covered, words):
    with pytest.raises(ValueError):
        still_readable(covered, words)


def test_one_string_is_refused(covered):
    with pytest.raises(TypeError):
        still_readable(covered, "Jane")


def test_exit_codes(covered, tmp_path, capsys):
    good, bad = tmp_path / "good.pdf", tmp_path / "bad.pdf"
    good.write_bytes(covered)
    bad.write_bytes(b"not a pdf")
    assert main(["check", str(good), "Jane"]) == 1
    assert "page 1" in capsys.readouterr().out
    assert main(["check", str(good), "Smith"]) == 0
    assert main(["check", str(bad), "Jane"]) == 2
    assert main(["check", str(tmp_path / "missing.pdf"), "Jane"]) == 2
