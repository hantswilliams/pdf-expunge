"""The parts `redact()` is built from, for a program that needs its own steps.

Advanced. `redact()` is the supported way to use pdf-expunge, and does all of
this in the right order. A program that must run the steps itself, with its
own reading of the pages between them, takes them from here and nowhere else
in the package.

These names may change in any release before 1.0. The changelog lists every
change to one, and `tests/test_engine.py` fails when one changes unnoticed.
Pin an exact version of pdf-expunge if you use them.

Pages are counted from 0 here (`page_index`) and boxes are in the page's
user space, as everywhere inside the package. Only `redact()` counts pages
from 1.

The order `redact()` runs them in:

1. `clean_bytes`: hidden data out, comments and form fields drawn into
   their pages.
2. `drop_annotations`: the links under a box, which would fail its page's
   check.
3. `redact_pages`: remove, check, and make a picture of each page that
   was refused or failed a check (`flatten`), its labels written over it.
4. `write_covers`, then `write_labels`, on each page that kept its text.
5. `finish_bytes`: the rest of the hidden data.
6. `left_in`: what hidden data is still there. Anything is a failure.
"""
from __future__ import annotations

from .content import Fonts, apply, layout, visible_box
from .flatten import (
    COVER_PAD,
    LABEL_FONT,
    MISPLACED,
    PLACE_TOL,
    RASTERIZE_DPI,
    Label,
    PageResult,
    flatten,
    label_width,
    picture,
    plain_number,
    redact_pages,
    save_bytes,
    write_covers,
    write_labels,
)
from .hidden import (
    bookmark_titles,
    clean_bytes,
    document_properties,
    drop_annotations,
    finish_bytes,
    left,
    left_in,
)
from .remove import PIXELS, UNDER, WHOLE, Box, Removal

__all__ = [
    "COVER_PAD",
    "LABEL_FONT",
    "MISPLACED",
    "PIXELS",
    "PLACE_TOL",
    "RASTERIZE_DPI",
    "UNDER",
    "WHOLE",
    "Box",
    "Fonts",
    "Label",
    "PageResult",
    "Removal",
    "apply",
    "bookmark_titles",
    "clean_bytes",
    "document_properties",
    "drop_annotations",
    "finish_bytes",
    "flatten",
    "label_width",
    "layout",
    "left",
    "left_in",
    "picture",
    "plain_number",
    "redact_pages",
    "save_bytes",
    "visible_box",
    "write_covers",
    "write_labels",
]
