from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import pypdfium2 as pdfium

from .check import still_readable


def main(argv: Sequence[str] | None = None) -> int:
    """Exit code 0: no word found. 1: a word was found. 2: the check didn't run."""
    parser = argparse.ArgumentParser(prog="pdf-expunge")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="say which words are still readable in a PDF's text")
    check.add_argument("pdf")
    check.add_argument("words", nargs="+", metavar="word")
    args = parser.parse_args(argv)

    try:
        found = still_readable(args.pdf, args.words)
    except (OSError, ValueError, pdfium.PdfiumError) as error:
        print(f"could not check {args.pdf}: {error}", file=sys.stderr)
        return 2
    for page, words in found.items():
        print(f"page {page}: still readable: {', '.join(words)}")
    if not found:
        print("not found in the page text (pictures and hidden data were not checked)")
    return 1 if found else 0
