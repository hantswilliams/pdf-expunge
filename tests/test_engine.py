"""`pdf_expunge.engine`: the names other programs build on, and what each takes.

A change here is a change for those programs. When this test fails, either
undo the change or update `EXPECTED` and say so in the changelog."""
from __future__ import annotations

import dataclasses
import inspect
import io

import pikepdf
from pikepdf import Dictionary, Name, String
from test_verify import HELLO, pdf_of

from pdf_expunge import engine

EXPECTED = {
    "Box": "tuple[float, float, float, float]",
    "COVER_PAD": "0.5",
    "Fonts": "(self, pdf_bytes)",
    "LABEL_FONT": "'/ExpungeHelv'",
    "Label": "tuple[tuple[float, float, float, float], str, float, int]",
    "MISPLACED": "'the boxes are not where the page is'",
    "PIXELS": "'pixels'",
    "PLACE_TOL": "0.5",
    "PageResult": "removal, image_removal, reasons, flattened, labels",
    "RASTERIZE_DPI": "150",
    "Removal": "glyphs, forms, images, images_out, drawings, cannot, unread, images_were, replaced",
    "UNDER": "0.1",
    "WHOLE": "'whole'",
    "apply": "(m, x, y)",
    "bookmark_titles": "(pdf)",
    "clean_bytes": "(data, *, signature_objects=False)",
    "document_properties": "(pdf)",
    "drop_annotations": "(data, boxes)",
    "finish_bytes": "(data)",
    "flatten": "(pdf, page_index, original, boxes, *, dpi=150, labels=())",
    "label_width": "(text, size)",
    "layout": "(page, fonts)",
    "left": "(pdf)",
    "left_in": "(data)",
    "picture": "(data, page_index, boxes, *, dpi=150)",
    "plain_number": "(value)",
    "redact_pages": "(original, boxes, *, words=None, text=True, images='pixels', drawings=True, share=0.1, "
                    "dpi=150, labels=None, image_boxes=None, whole_pages=None)",
    "save_bytes": "(pdf)",
    "visible_box": "(page)",
    "write_covers": "(pdf, page, boxes)",
    "write_labels": "(pdf, page, labels, unit=1.0)",
}


def described(value) -> str:
    """A name's shape: a function's arguments, a record's fields, or the value."""
    if dataclasses.is_dataclass(value):
        return ", ".join(field.name for field in dataclasses.fields(value))
    if inspect.isfunction(value) or inspect.isclass(value):
        signature = inspect.signature(value.__init__ if inspect.isclass(value) else value)
        bare = [parameter.replace(annotation=inspect.Parameter.empty) for parameter in signature.parameters.values()]
        return str(signature.replace(parameters=bare, return_annotation=inspect.Signature.empty))
    return repr(value)


def test_the_engine_holds_these_names_and_each_takes_what_it_did():
    assert sorted(engine.__all__) == sorted(EXPECTED)
    assert {name: described(getattr(engine, name)) for name in engine.__all__} == EXPECTED


def test_bookmark_titles_and_document_properties_read_what_the_file_says():
    with pikepdf.open(io.BytesIO(pdf_of(HELLO, HELLO))) as pdf:
        assert engine.bookmark_titles(pdf) == [] and engine.document_properties(pdf) == {}
        second = pdf.make_indirect(Dictionary(Title=String("Second")))
        first = pdf.make_indirect(Dictionary(Title=String("First"), Next=second))
        pdf.Root["/Outlines"] = pdf.make_indirect(Dictionary(Type=Name.Outlines, First=first, Last=second))
        pdf.trailer["/Info"] = pdf.make_indirect(Dictionary(Title=String("A made-up letter"), Author=String("Nobody")))
        assert engine.bookmark_titles(pdf) == ["First", "Second"]
        assert engine.document_properties(pdf) == {"title": "A made-up letter", "author": "Nobody", "subject": "",
                                                   "keywords": "", "creator": "", "producer": ""}


def test_the_engines_steps_in_redacts_order_leave_nothing_hidden():
    data, _ = engine.clean_bytes(pdf_of(HELLO))
    box = (127.5, 695, 160, 712)
    data, results = engine.redact_pages(engine.drop_annotations(data, {0: [box]}), {0: [box]})
    with pikepdf.open(io.BytesIO(data)) as pdf:
        engine.write_covers(pdf, pdf.pages[0], [box])
        engine.write_labels(pdf, pdf.pages[0], [(box, "[NAME]", 8.0, 0)])
        data = engine.save_bytes(pdf)
    data, _, _ = engine.finish_bytes(data)
    assert not results[0].flattened and engine.left_in(data) == {}
