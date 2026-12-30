from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from .check import still_readable
from .errors import PdfExpungeError, StillReadableError
from .redaction import redact


def _box(value: str) -> tuple[int, tuple[float, ...]]:
    try:
        page, *corners = value.split(",")
        if len(corners) != 4:
            raise ValueError
        return int(page), tuple(float(v) for v in corners)
    except ValueError:
        raise argparse.ArgumentTypeError("a box is PAGE,X0,Y0,X1,Y1, such as 1,72,700,180,715") from None


def main(argv: Sequence[str] | None = None) -> int:
    """Exit code 0: done, no word found. 1: a word is still readable. 2: it didn't run."""
    parser = argparse.ArgumentParser(prog="pdf-expunge")
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="say which words are still readable in a PDF's text")
    check.add_argument("pdf")
    check.add_argument("words", nargs="+", metavar="word")

    remove = commands.add_parser("redact", help="take what is under boxes, and all hidden data, out of a PDF")
    remove.add_argument("pdf")
    remove.add_argument("output", help="the new PDF; must not exist yet")
    remove.add_argument("--box", action="append", default=[], type=_box, metavar="PAGE,X0,Y0,X1,Y1",
                        help="page from 1; points from the page's bottom left; can be repeated")
    remove.add_argument("--must-not-remain", action="append", default=[], metavar="WORD",
                        help="write nothing if this is still readable on any page; can be repeated")

    args = parser.parse_args(argv)
    try:
        return _check(args) if args.command == "check" else _redact(args)
    except StillReadableError as error:
        print(f"nothing written: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, PdfExpungeError) as error:
        print(f"could not {args.command} {args.pdf}: {error}", file=sys.stderr)
        return 2


def _check(args: argparse.Namespace) -> int:
    found = still_readable(args.pdf, args.words)
    for page, words in found.items():
        print(f"page {page}: still readable: {', '.join(words)}")
    if not found:
        print("not found in the page text (pictures and hidden data were not checked)")
    return 1 if found else 0


def _redact(args: argparse.Namespace) -> int:
    output = Path(args.output)
    if output.exists():
        raise FileExistsError(f"{output} is already there, and is never overwritten")
    boxes: dict[int, list] = {}
    for page, box in args.box:
        boxes.setdefault(page, []).append(box)
    result = redact(args.pdf, boxes, args.must_not_remain)
    with output.open("xb") as file:      # x: fails if the file came to be there meanwhile
        file.write(result.pdf)
    for number, page in result.report.pages.items():
        if page.became_picture:
            print(f"page {number}: now a picture, its text can't be searched ({'; '.join(page.reasons)})")
        else:
            print(f"page {number}: {page.characters} characters removed, {page.pictures_changed} pictures changed, "
                  f"{page.pictures_removed} pictures and {page.drawings_removed} drawings removed")
    if result.report.hidden_summary:
        print(f"hidden data: {result.report.hidden_summary}")
    print(f"wrote {output}")
    return 0
