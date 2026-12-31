"""pdf_expunge.remove: text under a box goes, everything else stays where
it was. Made-up pages. "Hello World" in 10 pt Helvetica at x 100: H 100,
e 107.22, l 112.78, l 115, o 117.22, the space 122.78, W 125.56, o 135,
r 140.56, l 143.89, d 146.11 to 151.67. A glyph goes once a tenth of its
cell is under a box, so the boxes here stop just inside the cells they mean.
"""
from __future__ import annotations

import io

import pdfplumber
import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name
from test_content import helvetica, identity_h

from pdf_expunge.content import Fonts, layout
from pdf_expunge.remove import remove_text, under

LINE = (0, 695, 612, 712)            # the whole text line at y 700
WORLD = (127.5, 695, 160, 712)


class Doc:
    """A made-up PDF, opened as the redactor gets one: `pdf` and its fonts."""

    def __init__(self, *contents: bytes, build=None):
        new = pikepdf.new()
        resources = new.make_indirect(Dictionary(Font=Dictionary(F1=helvetica(new), F2=identity_h(new))))
        if build:
            build(new, resources)
        for content in contents:
            new.add_blank_page(page_size=(612, 792))
            page = new.pages[-1]
            page.obj["/Contents"] = new.make_stream(content)
            page.obj["/Resources"] = resources                  # one dictionary, shared by every page
        self.data = self._bytes(new)
        self.pdf = pikepdf.open(io.BytesIO(self.data))
        self.fonts = Fonts(self.data)

    @staticmethod
    def _bytes(pdf: pikepdf.Pdf) -> bytes:
        buf = io.BytesIO()
        pdf.save(buf)
        return buf.getvalue()

    def glyphs(self, page: int = 0, *, saved: bool = False) -> list[tuple]:
        """(code, where) of every glyph, from the open document or from what it saves."""
        if saved:
            data = self._bytes(self.pdf)
            pdf, fonts = pikepdf.open(io.BytesIO(data)), Fonts(data)
        else:
            pdf, fonts = self.pdf, self.fonts
        return [(g.cid, round(g.origin[0], 3), round(g.origin[1], 3))
                for g in layout(pdf.pages[page], fonts).all_glyphs()]

    def remove(self, boxes, page: int = 0):
        before = layout(self.pdf.pages[page], self.fonts)
        self.stay = [(g.cid, round(g.origin[0], 3), round(g.origin[1], 3))
                     for g in before.all_glyphs() if not under(g, boxes)]
        return remove_text(self.pdf, self.pdf.pages[page], boxes, self.fonts)

    def text(self, page: int = 0) -> str:
        """What an independent reader finds on the saved page."""
        with pdfplumber.open(io.BytesIO(self._bytes(self.pdf))) as doc:
            return doc.pages[page].extract_text() or ""

    def every_stream(self) -> bytes:
        saved = pikepdf.open(io.BytesIO(self._bytes(self.pdf)))
        return b"\n".join(o.read_bytes() for o in saved.objects if isinstance(o, pikepdf.Stream))


def check(doc: Doc, boxes, *, page: int = 0, removed: int):
    """Remove, and hold the page to the rule: every glyph not under a box is
    where it was, and no other glyph is left."""
    done = doc.remove(boxes, page)
    assert not done.cannot and done.glyphs == removed
    assert doc.glyphs(page, saved=True) == doc.stay
    return done


def test_the_end_of_a_string_goes_and_the_rest_stays_put():
    doc = Doc(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET")
    check(doc, [WORLD], removed=5)
    assert doc.text() == "Hello"
    assert b"World" not in doc.every_stream()


def test_the_middle_of_a_string_goes_and_both_ends_stay_put():
    doc = Doc(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET")
    check(doc, [(115.1, 695, 134.9, 712)], removed=4)         # "lo W"
    assert doc.text().replace(" ", "") == "Helorld"


def test_two_boxes_on_one_operator():
    doc = Doc(b"BT /F1 10 Tf 100 700 Td (Hello World Hello World) Tj ET")
    check(doc, [(100.1, 695, 122.7, 712), (154.5, 695, 177.2, 712)], removed=10)
    assert doc.text().split() == ["World", "World"]


def test_kerning_numbers_in_a_tj_array_are_kept_and_survivors_do_not_move():
    doc = Doc(b"BT /F1 10 Tf 100 700 Td [(Hel) -120 (lo) 300 ( Wor) -55.5 (ld)] TJ (after) Tj ET")
    check(doc, [(116.3, 695, 120.9, 712)], removed=2)         # "lo", drawn 1.2 pt on by the -120


def test_spacing_and_scaling_do_not_move_survivors():
    doc = Doc(b"BT /F1 10 Tf 1.5 Tc 3 Tw 80 Tz 2 Ts 100 700 Td (Hello World Hello) Tj ( more) Tj ET")
    done = doc.remove([(125, 695, 160, 715)])
    assert done.glyphs and not done.cannot
    assert doc.glyphs(saved=True) == doc.stay


@pytest.mark.parametrize("content", [
    b"BT /F1 10 Tf 1.5 Tc 100 700 Td (Hello World) Tj ET",
    b"BT /F1 10 Tf 1.5 Tc 100 700 Td [(He) -80 (llo World)] TJ ET",
    b"BT /F1 10 Tf 1.5 Tc 100 700 Td [-200 (Hello) 30 ( World)] TJ ET",
    b"BT /F1 10 Tf 1.5 Tc 100 700 Td [() (Hello World)] TJ (more) Tj ET",
])
@pytest.mark.parametrize("box", [(99, 695, 112, 712), (99, 695, 109, 712), (118, 695, 135, 712)])
def test_the_checks_own_reader_also_finds_survivors_where_they_were(content, box):
    """pdfminer places text after a TJ number its own way; what stays must not
    move in its reading either, or the check would see the page change."""
    doc = Doc(content)

    def boxes_of(data: bytes) -> list[tuple]:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            return [(c["text"], round(c["x0"], 3), round(c["top"], 3)) for c in pdf.pages[0].chars]

    before = boxes_of(doc.data)
    glyphs = list(layout(doc.pdf.pages[0], doc.fonts).all_glyphs())
    assert len(glyphs) == len(before)
    stay = [b for g, b in zip(glyphs, before) if not under(g, [box])]
    done = doc.remove([box])
    assert done.glyphs and not done.cannot
    assert boxes_of(doc._bytes(doc.pdf)) == stay
    assert doc.glyphs(saved=True) == doc.stay


def test_a_string_removed_whole_still_holds_its_place_in_the_line():
    doc = Doc(b"BT /F1 10 Tf 100 700 Td (Hello ) Tj (World) Tj ( again) Tj ET")
    check(doc, [(127.5, 695, 151.6, 712)], removed=5)
    assert doc.text() == "Hello again"


def test_quote_operators_keep_their_line_moves():
    doc = Doc(b"BT /F1 10 Tf 14 TL 100 714 Td (Hello World) ' 2 1 (Hello World) \" (last) ' ET")
    done = doc.remove([(127.5, 680, 200, 712)])            # "World" on both lines, and the wider second space
    assert done.glyphs == 11 and not done.cannot
    assert doc.glyphs(saved=True) == doc.stay
    assert doc.text().split() == ["Hello", "Hello", "last"]


def test_two_byte_codes_go_whole():
    doc = Doc(b"BT /F2 10 Tf 100 700 Td <0003000400030004> Tj ET")
    check(doc, [(105.1, 695, 110.9, 712)], removed=1)         # the second code, 105 to 111
    assert [c for c, *_ in doc.glyphs(saved=True)] == [3, 3, 4]


def form_with(content: bytes, matrix=(1, 0, 0, 1, 0, 0)):
    def build(pdf, resources):
        form = pdf.make_stream(content)
        form["/Type"], form["/Subtype"], form["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 612, 792])
        form["/Matrix"] = Array(list(matrix))
        form["/Resources"] = Dictionary(Font=Dictionary(F1=resources["/Font"]["/F1"]))
        resources["/XObject"] = Dictionary(Fm1=form)
    return build


def test_a_form_drawn_twice_loses_its_text_only_where_the_box_is():
    doc = Doc(b"/Fm1 Do q 1 0 0 1 0 -100 cm /Fm1 Do Q", b"/Fm1 Do",
              build=form_with(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET"))
    shared = doc.pdf.pages[1].obj["/Resources"].objgen
    done = check(doc, [WORLD], removed=5)
    assert done.forms == 1
    assert doc.text(0).split() == ["Hello", "Hello", "World"]      # the placement 100 pt lower is whole
    assert doc.text(1) == "Hello World"                             # and so is the other page
    assert doc.pdf.pages[1].obj["/Resources"].objgen == shared      # whose resources were not touched
    assert "/ExpungeR1" not in doc.pdf.pages[1].obj["/Resources"]["/XObject"]


def test_a_form_inside_a_form():
    def build(pdf, resources):
        form_with(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET")(pdf, resources)
        outer = pdf.make_stream(b"q 1 0 0 1 20 0 cm /Fm1 Do Q")
        outer["/Type"], outer["/Subtype"], outer["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 612, 792])
        outer["/Resources"] = Dictionary(XObject=Dictionary(Fm1=resources["/XObject"]["/Fm1"]))
        resources["/XObject"]["/Outer"] = outer

    doc = Doc(b"/Outer Do /Fm1 Do", build=build)
    done = check(doc, [(147.5, 695, 180, 712)], removed=5 + 1)         # "World" moved 20 right; "d" of the other
    assert done.forms == 3                                          # the outer form, the form in it, the page's own use


def test_a_changed_page_lists_only_what_it_still_draws():
    """A form or image listed and not drawn stays in the saved file: here the
    inner form, which the page lists but draws only through the outer one,
    and a form nothing draws at all."""
    def build(pdf, resources):
        form_with(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET")(pdf, resources)
        outer = pdf.make_stream(b"/Fm1 Do")
        outer["/Type"], outer["/Subtype"], outer["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 612, 792])
        outer["/Resources"] = Dictionary(XObject=Dictionary(Fm1=resources["/XObject"]["/Fm1"]))
        resources["/XObject"]["/Outer"] = outer
        form_with(b"BT /F1 10 Tf 100 600 Td (Never drawn) Tj ET")(pdf, spare := Dictionary(Font=resources["/Font"]))
        resources["/XObject"]["/Spare"] = spare["/XObject"]["/Fm1"]
    doc = Doc(b"/Outer Do", build=build)
    check(doc, [WORLD], removed=5)
    assert set(doc.pdf.pages[0].obj["/Resources"]["/XObject"].keys()) == {"/ExpungeR1"}
    assert b"World" not in doc.every_stream() and b"Never drawn" not in doc.every_stream()


def test_a_form_with_no_resources_of_its_own_still_finds_what_it_draws():
    """Such a form looks its names up where it is drawn, so the page must go
    on listing them: one that loses text, and one that does not."""
    def build(pdf, resources):
        form_with(b"BT /F1 10 Tf 100 500 Td (Other words) Tj ET")(pdf, resources)
        other = resources["/XObject"]["/Fm1"]
        form_with(b"BT /F1 10 Tf 100 600 Td (Kept words) Tj ET")(pdf, resources)
        resources["/XObject"]["/Fm2"] = other
        for name, content in (("/Bare", b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET /Fm1 Do"),
                              ("/Still", b"/Fm2 Do")):
            bare = pdf.make_stream(content)
            bare["/Type"], bare["/Subtype"], bare["/BBox"] = Name.XObject, Name.Form, Array([0, 0, 612, 792])
            resources["/XObject"][name] = bare
    doc = Doc(b"/Bare Do /Still Do", build=build)
    check(doc, [WORLD], removed=5)
    assert doc.text(0).split() == ["Hello", "Kept", "words", "Other", "words"]


def test_a_scaled_and_turned_form():
    doc = Doc(b"/Fm1 Do", build=form_with(b"BT /F1 10 Tf 100 100 Td (Hello World) Tj ET", (0, 2, -2, 0, 400, 100)))
    done = doc.remove([(150, 350, 250, 420)])               # the line runs up the page from y 300
    assert done.glyphs and not done.cannot
    assert doc.glyphs(saved=True) == doc.stay


def test_a_copy_of_the_text_beside_it_goes_too():
    doc = Doc(b"BT /F1 10 Tf 100 700 Td (Hello ) Tj /Span <</ActualText (World) /Lang (en)>> BDC (World) Tj EMC ET")
    check(doc, [WORLD], removed=5)
    assert b"World" not in doc.every_stream() and b"/Lang" in doc.every_stream()


def test_a_copy_of_the_text_on_the_page_around_a_form_goes_too():
    """The tag is in the page's
    content, the glyph that goes in the form it draws."""
    doc = Doc(b"/Span <</ActualText (Hello World) /Lang (en)>> BDC /Fm1 Do EMC",
              build=form_with(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET"))
    check(doc, [WORLD], removed=5)
    assert b"World" not in doc.every_stream() and b"/Lang" in doc.every_stream()


def test_a_copy_in_a_named_list_around_a_form_leaves_the_page_whole():
    def build(pdf, resources):
        form_with(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET")(pdf, resources)
        resources["/Properties"] = Dictionary(P1=Dictionary(ActualText=pikepdf.String("Hello World")))
    doc = Doc(b"/Span /P1 BDC /Fm1 Do EMC", build=build)
    done = doc.remove([WORLD])
    assert done.cannot == ["a copy of the text in a named property list"] and not done.changed


@pytest.mark.parametrize("content, boxes, why", [
    (b"BT /F1 10 Tf 100 700 Td 5 Tr (Hello World) Tj ET", [WORLD], "text used as a clipping shape"),
    (b"BT /F1 10 Tf 100 700 Td (Hello\t World) Tj ET", [WORLD], "text after a code the font gives no width"),
    (b"BT /Nope 10 Tf 100 100 Td (x) Tj ET BT /F1 10 Tf 100 700 Td (Hello World) Tj ET", [WORLD], "font not readable"),
    (b"BT /F1 10 Tf 100 700 Td /Span /P1 BDC (Hello World) Tj EMC ET", [WORLD],
     "a copy of the text in a named property list"),
])
def test_what_it_cannot_remove_with_certainty_it_leaves_whole(content, boxes, why):
    def build(pdf, resources):
        resources["/Properties"] = Dictionary(P1=Dictionary(ActualText=pikepdf.String("Hello World")))

    doc = Doc(content, build=build)
    before = doc.pdf.pages[0].obj["/Contents"].read_bytes()
    done = doc.remove(boxes)
    assert done.cannot == [why] and not done.changed
    assert doc.pdf.pages[0].obj["/Contents"].read_bytes() == before


def test_a_tab_does_not_stop_removal_of_text_placed_afresh_after_it():
    doc = Doc(b"BT /F1 10 Tf 100 720 Td (a\t) Tj 0 -20 Td (Hello World) Tj ET")
    check(doc, [WORLD], removed=5)


def test_doubtful_glyphs_go_when_the_box_takes_all_of_them():
    """After a code with no width, where the rest of the line stands is
    a guess; with every glyph from that code to the next fresh placement
    under a box, nothing depends on the guess."""
    doc = Doc(b"BT /F1 10 Tf 100 700 Td (Hello\t\t\t\t) Tj ( World) Tj 0 -20 Td (Kept line) Tj ET")
    check(doc, [LINE], removed=15)
    assert doc.text() == "Kept line"
    # a box that takes only part of the doubtful run still leaves the page whole
    doc = Doc(b"BT /F1 10 Tf 100 700 Td (Hello\t\t\t\t) Tj ( World) Tj 0 -20 Td (Kept line) Tj ET")
    assert doc.remove([WORLD]).cannot == ["text after a code the font gives no width"]


def test_no_box_on_any_text_changes_nothing():
    doc = Doc(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET")
    contents = doc.pdf.pages[0].obj["/Contents"].objgen
    done = doc.remove([(300, 300, 400, 400)])
    assert not done.glyphs and not done.changed
    assert doc.pdf.pages[0].obj["/Contents"].objgen == contents
