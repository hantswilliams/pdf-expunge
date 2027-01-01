"""llms.txt, the guide for AI models, keeps up with the package."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pdf_expunge

ROOT = Path(__file__).resolve().parents[1]
GUIDE = (ROOT / "llms.txt").read_text()


def test_it_names_everything_public_and_the_current_version():
    missing = [name for name in pdf_expunge.__all__ if name not in GUIDE]
    assert not missing
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert f'pdf-expunge=={version}' in GUIDE


def test_its_example_call_runs_as_written(tmp_path, monkeypatch):
    from test_verify import HELLO, pdf_of
    monkeypatch.chdir(tmp_path)
    (tmp_path / "letter.pdf").write_bytes(pdf_of(HELLO + b" BT /F1 10 Tf 72 703 Td (Jane Example) Tj ET"))
    example = re.search(r"## The one call\n\n```python\n(.*?)```", GUIDE, re.DOTALL).group(1)
    names: dict = {}
    exec(example, names)      # noqa: S102
    assert names["result"].report.pages[1].labels == 1
    assert pdf_expunge.still_readable("letter-redacted.pdf", ["Jane Example"]) == {}
