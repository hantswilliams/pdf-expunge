"""Hidden data: nothing a PDF keeps off its pages survives `redact()`.

Every PDF here is made up, with made-up people hidden in each place a PDF
keeps text off its pages (tests/hidden_kinds.py, tests/fixtures/pdf_hidden).
The saved bytes are searched with every stream decoded.
"""
from __future__ import annotations

import base64
import io
import zlib
from pathlib import Path

import numpy as np
import pdfplumber
import pikepdf
import pypdfium2 as pdfium
import pytest
from hidden_kinds import KINDS, MORE_KINDS, ON_PAGE, VALUES, found_values, make
from pikepdf import Array, Dictionary, Name, String
from PIL import Image

from pdf_expunge import HiddenDataError, redact
from pdf_expunge.hidden import CATALOG_KEEP, PAGE_KEEP, clean_bytes, describe, left_in

FIXTURES = Path(__file__).parent / "fixtures"
EVERYWHERE = (FIXTURES / "pdf_hidden" / "everywhere.pdf").read_bytes()
RECORD = sorted((FIXTURES / "pdf_record").glob("*.pdf"))


def page_text(data: bytes) -> str:
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


def boxes_over(data: bytes, *values: str) -> dict[int, list[tuple]]:
    """A box over every place `values` are read on the pages, once cleaned:
    a comment or a field is only then part of its page."""
    out: dict[int, list[tuple]] = {}
    with pdfplumber.open(io.BytesIO(clean_bytes(data)[0])) as pdf:
        for number, page in enumerate(pdf.pages, 1):
            for value in values:
                for hit in page.search(value, regex=False):
                    out.setdefault(number, []).append(
                        (hit["x0"] - 1, page.height - hit["bottom"] - 1, hit["x1"] + 1, page.height - hit["top"] + 1))
    return out


# ---- through redact() ------------------------------------------------------------------

@pytest.mark.parametrize("utf8", [False, True], ids=["UTF-16 strings", "PDF 2.0 UTF-8 strings"])
@pytest.mark.parametrize("kind", KINDS + MORE_KINDS)
def test_no_made_up_value_is_left_in_the_saved_bytes(kind, utf8):
    data = make(kind, utf8=utf8)
    result = redact(data, boxes_over(data, ON_PAGE, *VALUES[kind]), [ON_PAGE, *VALUES[kind]])
    assert found_values(result.pdf, [ON_PAGE, *VALUES[kind]]) == []
    assert left_in(result.pdf) == {} and result.report.picture_pages == []
    with pikepdf.open(io.BytesIO(result.pdf)) as pdf:
        assert set(pdf.Root.keys()) <= CATALOG_KEEP
        assert all(set(p.obj.keys()) <= PAGE_KEEP for p in pdf.pages)
        assert not any(isinstance(o, (Dictionary, pikepdf.Stream)) and "/AF" in o for o in pdf.objects)


def test_a_person_in_every_hidden_place_is_in_none_of_them_afterwards():
    name, email = "Quentin Marlowe", "qmarlowe@example.org"
    result = redact(EVERYWHERE, boxes_over(EVERYWHERE, name, email), [name, email])
    assert found_values(result.pdf, [name, email, "Marlowe", "621000001"]) == []
    hidden = result.report.hidden
    assert {k: hidden[k] for k in ("attachments", "bookmarks", "comments", "form_fields", "links", "page_labels",
                                   "layers")} == {"attachments": 2, "bookmarks": 2, "comments": 2, "form_fields": 1,
                                                  "links": 1, "page_labels": 1, "layers": 1}
    assert hidden["tagged_text"] >= 1 and "2 bookmarks removed" in result.report.hidden_summary
    assert "Leave this line alone." in page_text(result.pdf)
    with pikepdf.open(io.BytesIO(result.pdf)) as pdf:
        assert "/Info" not in pdf.trailer and "/Metadata" not in pdf.Root


def test_a_reply_to_a_comment_goes_with_it():
    data = (FIXTURES / "pdf_record" / "replies.pdf").read_bytes()
    result = redact(data, {})
    assert result.report.hidden["comments"] == 3
    assert found_values(result.pdf, ["Done. Reference", "Call Marisol"]) == []
    assert "Checked by Ines Varga-Holm" in page_text(result.pdf)      # a comment that shows on the page


def test_form_data_with_no_field_on_any_page_goes():
    data = _form(pikepdf.new(), [], winansi=True)
    with pikepdf.open(io.BytesIO(data)) as pdf:
        pdf.Root.AcroForm.Fields = Array([pdf.make_indirect(Dictionary(FT=Name.Tx, T=String("a"),
                                                                       V=String("Cressida Fenwright")))])
        out = io.BytesIO()
        pdf.save(out)
    result = redact(out.getvalue(), {})
    assert result.report.hidden["removed"] == ["form_data"]
    assert found_values(result.pdf, ["Cressida Fenwright"]) == []


INLINE_WRAPS = {
    "as it is": (b"/DCT", lambda b: b),
    "ASCII85": (b"[/A85 /DCT]", lambda b: base64.a85encode(b) + b"~>"),
    "hex": (b"[/AHx /DCT]", lambda b: b.hex().encode() + b">"),
    "Flate": (b"[/Fl /DCT]", zlib.compress),
}


@pytest.mark.parametrize("place", ["page", "page in parts", "form", "pattern", "Type3 glyph"])
@pytest.mark.parametrize("wrap", INLINE_WRAPS)
def test_a_jpeg_written_into_the_instructions_loses_its_metadata_and_no_pixel(wrap, place):
    def picture(data: bytes):
        with pikepdf.open(io.BytesIO(data)) as pdf:
            for obj in pdf.objects:
                if isinstance(obj, pikepdf.Stream) and b"BI" in obj.read_bytes():
                    for step in pikepdf.parse_content_stream(obj):
                        if isinstance(step, pikepdf.ContentStreamInlineImage):
                            raw = step.iimage._data._inline_image_raw_bytes()
                            stream = pdf.make_stream(raw)
                            stream["/Filter"] = Array([Name(f) for f in step.iimage.filters[:-1]])
                            return stream.read_bytes()

    noise = Image.fromarray(np.random.default_rng(1).integers(0, 256, (24, 24, 3), dtype=np.uint8))
    exif = Image.Exif()
    exif[0x013B] = "Zebulon Quarrington"
    buf = io.BytesIO()
    noise.save(buf, "JPEG", exif=exif.tobytes(), comment=b"Zebulon Quarrington")
    jpeg = buf.getvalue()
    name, encode = INLINE_WRAPS[wrap]
    drawn = b"q 50 0 0 50 10 10 cm BI /W 24 /H 24 /CS /RGB /BPC 8 /F " + name + b" ID " + encode(jpeg) + b"\nEI Q"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    box = Array([0, 0, 200, 200])
    if place == "page":
        page.obj.Contents = pdf.make_stream(drawn)
    elif place == "page in parts":
        page.obj.Contents = Array([pdf.make_stream(b"q"), pdf.make_stream(drawn), pdf.make_stream(b"Q")])
    elif place == "form":
        page.obj.Resources = Dictionary(XObject=Dictionary(Fm1=pdf.make_stream(
            drawn, Type=Name.XObject, Subtype=Name.Form, BBox=box)))
        page.obj.Contents = pdf.make_stream(b"/Fm1 Do")
    elif place == "pattern":
        page.obj.Resources = Dictionary(Pattern=Dictionary(P1=pdf.make_stream(
            drawn, Type=Name.Pattern, PatternType=1, PaintType=1, TilingType=1, BBox=box, XStep=200, YStep=200,
            Resources=Dictionary())))
        page.obj.Contents = pdf.make_stream(b"/Pattern cs /P1 scn 0 0 200 200 re f")
    else:
        page.obj.Resources = Dictionary(Font=Dictionary(F1=pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.Type3, FontBBox=box, FontMatrix=Array([0.01, 0, 0, 0.01, 0, 0]),
            CharProcs=Dictionary(a=pdf.make_stream(b"100 0 d0 " + drawn)), FirstChar=97, LastChar=97,
            Widths=Array([100]), Encoding=Dictionary(Differences=Array([97, Name("/a")])), Resources=Dictionary()))))
        page.obj.Contents = pdf.make_stream(b"BT /F1 100 Tf 10 10 Td (a) Tj ET")
    out = io.BytesIO()
    pdf.save(out)
    data = out.getvalue()
    assert b"Zebulon" in picture(data)
    result = redact(data, {})
    after = picture(result.pdf)
    assert b"Zebulon" not in after and found_values(result.pdf, ["Zebulon Quarrington"]) == []
    assert result.report.hidden["picture_metadata"] == 1
    assert Image.open(io.BytesIO(after)).tobytes() == Image.open(io.BytesIO(jpeg)).tobytes()
    look = [pdfium.PdfDocument(d)[0].render(scale=1).to_numpy().tobytes() for d in (data, result.pdf)]
    assert look[0] == look[1] and len(set(look[0])) > 2
    assert "picture_metadata" not in redact(result.pdf, {}).report.hidden      # nothing left to take


def test_a_jpeg_in_the_instructions_that_cannot_be_read_whole_is_refused():
    """Its metadata could not be taken out for certain, so there is no PDF."""
    buf = io.BytesIO()
    Image.new("RGB", (24, 24)).save(buf, "JPEG", comment=b"Zebulon Quarrington")
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    page.obj.Contents = pdf.make_stream(
        b"q 50 0 0 50 10 10 cm BI /W 24 /H 24 /CS /RGB /BPC 8 /F /DCT ID " + buf.getvalue()[:-40] + b"\nEI Q")
    out = io.BytesIO()
    pdf.save(out)
    with pytest.raises(HiddenDataError):
        redact(out.getvalue(), {})


# ---- the steps -------------------------------------------------------------------------

def test_what_the_clean_leaves_is_only_what_the_finish_takes():
    made = {"everywhere": EVERYWHERE, **{p.stem: p.read_bytes() for p in RECORD}, **{k: make(k) for k in KINDS}}
    for name, data in made.items():
        cleaned, _ = clean_bytes(data)
        assert set(left_in(cleaned)) <= {"xmp", "tagged_text"}, name


def test_the_reader_finds_each_kind_as_it_comes():
    assert set(left_in(EVERYWHERE)) >= {"bookmarks", "comments", "form_fields", "attachments", "outside_links",
                                        "page_labels", "layers", "tagged_text", "xmp"}
    want = {"associated files": {"attachments": 3}, "signature data": {"form_fields": 2},
            "named destinations": {"named_destinations": 2}, "other catalog and page data": {"other_data": 5}}
    for kind, counts in want.items():
        got = left_in(make(kind))
        assert {k: got.get(k) for k in counts} == counts, (kind, got)
    assert left_in(make("signature data"))["signature_data"]
    assert left_in((FIXTURES / "pdf_hidden" / "associated_files.pdf").read_bytes()) == {"attachments": 3}


def test_describe_in_words():
    assert describe({"bookmarks": 12, "comments": 2, "attachments": 1, "removed": ["javascript", "tagged_structure"]}) \
        == "12 bookmarks removed, 2 comments flattened, 1 attachment removed, JavaScript, tagged structure"
    assert describe({}) == ""


def test_dropping_one_annotation_written_in_the_list_keeps_the_others():
    """Annotations written inside /Annots have no object number to tell them apart."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Annots = Array([Dictionary(Type=Name.Annot, Subtype=Name.Link, Rect=Array([10, y, 50, y + 10]), **more)
                             for y, more in ((10, {"Dest": Array([page.obj, Name.Fit])}),
                                             (30, {"A": Dictionary(S=Name.URI, URI=String("https://example.org"))}))])
    out = io.BytesIO()
    pdf.save(out)
    cleaned, counts = clean_bytes(out.getvalue())
    assert counts["links"] == 1
    with pikepdf.open(io.BytesIO(cleaned)) as pdf:
        assert [int(a.Rect[1]) for a in pdf.pages[0].obj.Annots] == [10]


@pytest.mark.parametrize("written", [
    "UTF-8 string", "UTF-8 decomposed", "UTF-16 string", "PDFDocEncoding", "escaped in a stream", "compressed stream"])
def test_the_saved_bytes_search_finds_a_value_however_it_is_written(written):
    import unicodedata
    import zlib
    value = "Zoë Ångström"
    pdf = pikepdf.new()
    page = pdf.add_blank_page()
    if written.startswith("UTF-8"):
        form = unicodedata.normalize("NFD" if "decomposed" in written else "NFC", value)
        pdf.Root.X = String(b"\xef\xbb\xbf" + form.encode())
    elif written == "UTF-16 string":
        pdf.Root.X = String(b"\xfe\xff" + value.encode("utf-16-be"))
    elif written == "PDFDocEncoding":
        pdf.Root.X = String(value.encode("pdfdoc"))
    elif written == "escaped in a stream":
        page.contents_add(pdf.make_stream(b"BT (Zo\\353 \\305ngstr\\366m) Tj ET"))
    else:
        page.contents_add(pdf.make_stream(zlib.compress(value.encode("cp1252")), Filter=Name.FlateDecode))
    out = io.BytesIO()
    pdf.save(out, min_version="2.0")
    assert found_values(out.getvalue(), [value]) == [value]


# ---- form fields -----------------------------------------------------------------------

def _form(pdf, values: list[str], *, winansi: bool, need: bool = True, drawn=()) -> bytes:
    font = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica,
                                        **({"Encoding": Name.WinAnsiEncoding} if winansi else {})))
    page = pdf.add_blank_page(page_size=(612, 792))
    widgets = []
    for i, value in enumerate(values):
        w = Dictionary(Type=Name.Annot, Subtype=Name.Widget, FT=Name.Tx, T=String(f"f{i}"), V=String(value),
                       Rect=Array([72, 700 - 40 * i, 500, 720 - 40 * i]), F=4, DA=String("/Helv 11 Tf 0 g"),
                       P=page.obj)
        if i in drawn:
            w.AP = Dictionary(N=pdf.make_stream(b"BT /Helv 11 Tf 2 6 Td (drawn by its app) Tj ET",
                                                Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 428, 20]),
                                                Resources=Dictionary(Font=Dictionary(Helv=font))))
        widgets.append(pdf.make_indirect(w))
    page.obj.Annots = Array(widgets)
    pdf.Root.AcroForm = Dictionary(Fields=Array(widgets), NeedAppearances=need, DA=String("/Helv 11 Tf 0 g"),
                                   DR=Dictionary(Font=Dictionary(Helv=font)))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def _stored_values(data: bytes) -> list[str]:
    """Every /V left in any object of the file (the form's stored values)."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        return [str(o.V) for o in pdf.objects if isinstance(o, Dictionary) and "/V" in o]


def test_a_filled_fields_value_is_drawn_and_no_object_keeps_it():
    data = _form(pikepdf.new(), ["Cressida Fenwright", "Zoë Ångström"], winansi=True)
    cleaned, counts = clean_bytes(data)
    assert counts["form_fields"] == 2 and "not_drawn" not in counts
    assert _stored_values(cleaned) == []                       # the form's stored values: gone
    text = page_text(cleaned)
    assert "Cressida Fenwright" in text and "Zoë Ångström" in text      # what it showed: page text now
    assert left_in(cleaned) == {}


def test_a_field_drawn_by_its_app_is_not_drawn_twice_when_the_form_asks_for_new_drawings():
    cleaned, _ = clean_bytes(_form(pikepdf.new(), ["Cressida Fenwright"], winansi=True, drawn=(0,)))
    assert page_text(cleaned) == "Cressida Fenwright"


def test_a_non_latin_field_is_drawn_or_removed_and_counted():
    """qpdf writes "?" for what its font cannot encode: such a field is
    removed and counted, never drawn wrong."""
    greek, chinese, latin = "Ἀλέξανδρος Πάππας", "王小明", "Plain Name"
    cleaned, counts = clean_bytes(_form(pikepdf.new(), [greek, chinese, latin], winansi=False))
    assert counts["not_drawn"] == 2 and counts["form_fields"] == 3
    text = page_text(cleaned)
    assert "Plain Name" in text and "?" not in text
    assert found_values(cleaned, [greek, chinese]) == [] and _stored_values(cleaned) == []


def test_a_field_drawn_by_its_app_keeps_its_drawing_unless_the_form_asks_for_new_ones():
    kept, counts = clean_bytes(_form(pikepdf.new(), ["Ἀλέξανδρος"], winansi=False, need=False, drawn=(0,)))
    assert "drawn by its app" in page_text(kept) and "not_drawn" not in counts
    # with nothing drawn and nothing asked for, there is nothing to draw: removed, counted
    gone, counts = clean_bytes(_form(pikepdf.new(), ["Cressida Fenwright"], winansi=True, need=False))
    assert counts["not_drawn"] == 1 and found_values(gone, ["Cressida Fenwright"]) == []


# ---- annotations never shown on screen -------------------------------------------------

UNSEEN_NAME = "Perpetua Hollingsworth-Vane"
UNSEEN_FLAGS = {"Hidden": 2, "NoView": 32, "NoView and Print": 32 | 4}


def _unseen(subtype: str, flag: int) -> bytes:
    """A page with one annotation whose drawing holds a made-up name."""
    pdf = pikepdf.new()
    font = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica,
                                        Encoding=Name.WinAnsiEncoding))
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = Dictionary(Font=Dictionary(F1=font))
    page.obj.Contents = pdf.make_stream(b"BT /F1 12 Tf 72 720 Td (Plain page text) Tj ET")
    drawing = pdf.make_stream(f"BT /F1 11 Tf 2 6 Td ({UNSEEN_NAME}) Tj ET".encode(), Type=Name.XObject,
                              Subtype=Name.Form, BBox=Array([0, 0, 300, 20]),
                              Resources=Dictionary(Font=Dictionary(F1=font)))
    annot = Dictionary(Type=Name.Annot, Subtype=Name(subtype), Rect=Array([72, 600, 372, 620]), F=flag,
                       AP=Dictionary(N=drawing))
    if subtype == "/Widget":
        annot.update({"/FT": Name.Tx, "/T": String("f"), "/V": String(UNSEEN_NAME), "/DA": String("/F1 11 Tf 0 g")})
    annot = pdf.make_indirect(annot)
    page.obj.Annots = Array([annot])
    if subtype == "/Widget":
        pdf.Root.AcroForm = Dictionary(Fields=Array([annot]), DR=Dictionary(Font=Dictionary(F1=font)))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


@pytest.mark.parametrize("flag", UNSEEN_FLAGS)
@pytest.mark.parametrize("subtype", ["/FreeText", "/Stamp", "/Widget"])
def test_an_annotation_never_shown_on_screen_is_not_drawn_and_left_nowhere(subtype, flag):
    result = redact(_unseen(subtype, UNSEEN_FLAGS[flag]), {})
    assert result.report.hidden["not_drawn"] == 1
    assert UNSEEN_NAME not in page_text(result.pdf) and "Plain page text" in page_text(result.pdf)
    assert found_values(result.pdf, [UNSEEN_NAME]) == []


def test_an_annotation_shown_on_screen_is_still_drawn():
    cleaned, counts = clean_bytes(_unseen("/FreeText", 4))
    assert UNSEEN_NAME in page_text(cleaned) and "not_drawn" not in counts


# ---- redaction marks -------------------------------------------------------------------

def _marked(*, quads: bool, colour=None) -> bytes:
    pdf = pikepdf.new()
    font = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica,
                                        Encoding=Name.WinAnsiEncoding))
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = Dictionary(Font=Dictionary(F1=font))
    page.obj.Contents = pdf.make_stream(
        b"BT /F1 11 Tf 72 720 Td 16 TL (Marked: Evangeline Strand) Tj T* (This line stays.) Tj "
        b"T* (Also marked: Cornelius Brandt) Tj ET")
    mark = Dictionary(Type=Name.Annot, Subtype=Name.Redact, Rect=Array([60, 680, 320, 735]), F=4, P=page.obj,
                      OverlayText=String("Removed for Odalys Penn"))
    if quads:
        q = []
        for y in (720, 688):
            q += [70, y + 12, 300, y + 12, 70, y - 4, 300, y - 4]
        mark.QuadPoints = Array(q)
    if colour is not None:
        mark.IC = Array(colour)
    page.obj.Annots = Array([pdf.make_indirect(mark)])
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def test_a_mark_over_two_lines_takes_its_quads_and_not_the_line_between():
    cleaned, counts = clean_bytes(_marked(quads=True))
    assert counts["redaction_marks"] == 1
    text = page_text(cleaned)
    assert "This line stays." in text
    assert "Evangeline" not in text and "Cornelius" not in text
    assert found_values(cleaned, ["Evangeline Strand", "Cornelius Brandt"]) == []
    assert left_in(cleaned) == {}


def test_a_mark_without_quads_takes_its_rect():
    cleaned, _ = clean_bytes(_marked(quads=False))
    assert "This line stays" not in page_text(cleaned)


def test_a_marks_overlay_text_is_never_drawn():
    cleaned, _ = clean_bytes(_marked(quads=True))
    assert "Odalys" not in page_text(cleaned)
    assert found_values(cleaned, ["Removed for Odalys Penn", "Odalys Penn"]) == []


def test_a_marks_area_is_painted_in_its_colour_or_black():
    def colour_at(data: bytes, x: float, y: float) -> tuple:
        page = pdfium.PdfDocument(data)[0]
        img = page.render(scale=1).to_pil().convert("RGB")
        return img.getpixel((int(x), int(792 - y)))
    black, _ = clean_bytes(_marked(quads=True))
    assert colour_at(black, 150, 724) == (0, 0, 0)
    red, _ = clean_bytes(_marked(quads=True, colour=[1, 0, 0]))
    assert colour_at(red, 150, 724) == (255, 0, 0)
    assert colour_at(red, 150, 704) == (255, 255, 255)          # the line between: not painted


# ---- places a list of things to remove would not name ----------------------------------

def test_a_link_to_a_named_place_still_goes_to_its_page():
    data, counts = clean_bytes(make("named destinations"))
    assert counts["named_destinations"] == 2
    with pikepdf.open(io.BytesIO(data)) as pdf:
        links = [a for a in pdf.pages[0].obj.Annots if a.get("/Subtype") == pikepdf.Name.Link]
        assert len(links) == 3
        first, second, third = links
        assert isinstance(first.Dest, pikepdf.Array) and first.Dest[0].objgen == pdf.pages[0].obj.objgen
        assert isinstance(second.A.D, pikepdf.Array)
        assert "/Dest" not in third                       # a name nothing defined: goes nowhere
        assert isinstance(pdf.Root.OpenAction.D, pikepdf.Array)
        assert "/Names" not in pdf.Root and "/Dests" not in pdf.Root


def test_a_file_that_still_holds_an_attachment_fails_its_check(tmp_path):
    """The check itself: an attached file hung somewhere new is still found."""
    with pikepdf.open(io.BytesIO(make("comments"))) as pdf:
        ef = pdf.make_stream(b"left behind", Type=pikepdf.Name.EmbeddedFile)
        pdf.pages[0].obj.Resources.Hidden = pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Filespec, F=pikepdf.String("x.txt"), EF=pikepdf.Dictionary(F=ef)))
        buf = io.BytesIO()
        pdf.save(buf)
    assert left_in(buf.getvalue()).get("attachments") == 1
