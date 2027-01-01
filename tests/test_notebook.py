"""The starter notebook still runs, and still shows what it says it shows."""
from __future__ import annotations

import json
from pathlib import Path

from pdf_expunge import still_readable

NOTEBOOK = Path(__file__).resolve().parents[1] / "examples" / "quickstart.ipynb"


def test_the_starter_notebook_runs_and_redacts_its_made_up_letter(tmp_path, monkeypatch, capsys):
    cells = json.loads(NOTEBOOK.read_text())["cells"]
    monkeypatch.chdir(tmp_path)      # it saves its result beside itself
    names: dict = {}
    for cell in cells:
        if cell["cell_type"] == "code":
            exec("".join(cell["source"]), names)      # noqa: S102
    printed = capsys.readouterr().out
    assert still_readable(names["covered_only"], ["Jane Example"]) == {1: ["Jane Example"]}
    assert still_readable(names["result"].pdf, ["Jane Example", "1 May 1970"]) == {}
    assert names["result"].report.pages[1].labels == 3
    assert "No PDF was returned" in printed and "author after:  None" in printed
    assert (tmp_path / "letter-redacted.pdf").read_bytes() == names["result"].pdf


def test_the_saved_notebook_shows_its_pictures_and_no_error():
    outputs = [output for cell in json.loads(NOTEBOOK.read_text())["cells"] for output in cell.get("outputs", [])]
    assert not [output for output in outputs if output["output_type"] == "error"]
    assert sum("image/png" in output.get("data", {}) for output in outputs) == 3
