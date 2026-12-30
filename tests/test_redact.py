"""`redact()`, the whole job in one call: what it promises, what it refuses,
and that no file, however odd, comes back with the content still in it."""
from __future__ import annotations

import io
import logging
import random
from pathlib import Path

import pdfplumber
import pikepdf
import pypdfium2 as pdfium
import pytest
from hidden_kinds import found_values
from pikepdf import Array, Dictionary, Name, String
from test_page_sizes import SIZES, sized
from test_verify import HELLO, WORLD, drawn, link_over, pdf_of, text

import pdf_expunge
from pdf_expunge import (
    BoxError,
    HiddenDataError,
    PasswordNeededError,
    PdfExpungeError,
    StillReadableError,
    UnreadablePdfError,
    redact,
    still_readable,
)
from pdf_expunge.cli import main

# text used as a clipping shape: refused, so its page becomes a picture
CLIPPING = b"BT /F1 10 Tf 100 700 Td 5 Tr (Hello World) Tj ET "
JANE = b" BT 0 Tr /F1 10 Tf 100 600 Td (Jane Example) Tj ET"
JANE_BOX = (95, 595, 180, 612)


def black(data: bytes, box, page: int = 0) -> bool:
    """The whole of `box`, on a page 792 high, is black."""
    x0, y0, x1, y1 = (round(v) for v in box)
    return bool((drawn(data, page)[792 - y1 + 1:792 - y0 - 1, x0 + 1:x1 - 1] < 16).all())


# --- what one call does -------------------------------------------------------------

def test_the_text_is_gone_the_box_is_black_and_the_report_says_so(tmp_path):
    data = pdf_of(HELLO, HELLO)
    path = tmp_path / "in.pdf"
    path.write_bytes(data)
    for given in (data, path, str(path)):
        result = redact(given, {1: [WORLD]})
        assert text(result.pdf, 0) == "Hello" and text(result.pdf, 1) == "Hello World"
        assert black(result.pdf, WORLD) and not black(result.pdf, WORLD, 1)
        page = result.report.pages[1]
        assert list(result.report.pages) == [1] and page.characters == 5 and not page.became_picture
    assert path.read_bytes() == data


def test_no_boxes_still_takes_the_hidden_data_out():
    pdf = pikepdf.open(io.BytesIO(pdf_of(HELLO)))
    pdf.docinfo[Name.Author] = "Jane Example"
    out = io.BytesIO()
    pdf.save(out)
    result = redact(out.getvalue(), {})
    assert found_values(result.pdf, ["Jane Example"]) == [] and text(result.pdf) == "Hello World"


def test_a_link_under_a_box_goes_and_its_page_keeps_its_text():
    data = pdf_of(b"BT /F1 10 Tf 100 700 Td (Hello World) Tj ET", keys=link_over((125, 696, 152, 708)))
    result = redact(data, {1: [WORLD]})
    assert not result.report.pages[1].became_picture and text(result.pdf) == "Hello"


def test_a_page_that_cannot_be_changed_safely_is_a_picture_and_the_report_says_why():
    result = redact(pdf_of(CLIPPING), {1: [WORLD]}, ["World"])
    assert result.report.picture_pages == [1]
    assert result.report.pages[1].reasons == ("not removed: text used as a clipping shape",)
    assert text(result.pdf) == "" and black(result.pdf, WORLD)


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
@pytest.mark.parametrize("name", SIZES)
def test_a_page_whose_size_is_set_for_the_whole_file_keeps_its_text(name, rotate):
    y = SIZES[name][1] - 100
    result = redact(sized(SIZES[name], rotate=rotate), {1: [(139, y - 3, 180, y + 11)]}, ["World"])
    assert result.report.picture_pages == [] and result.report.pages[1].characters == 5


def test_the_cover_is_in_place_after_a_page_with_a_stray_restore():
    """A Q with no q before it closed the wrapping, and what the page did next
    (here: everything a tenth of its size) then moved the black box."""
    data = pdf_of(HELLO + b" Q 0.1 0 0 0.1 0 0 cm")
    result = redact(data, {1: [WORLD]})
    assert not result.report.pages[1].became_picture and black(result.pdf, WORLD)
    data = pdf_of(b"q q " + HELLO + b" 0 0 5 5 re W n")            # and with saves never restored
    assert black(redact(data, {1: [WORLD]}).pdf, WORLD)


def test_the_same_file_gives_the_same_bytes_and_not_the_originals_id():
    pdf = pikepdf.open(io.BytesIO(pdf_of(HELLO)))
    pdf.trailer.ID = Array([String(b"original-id-0001"), String(b"original-id-0002")])
    out = io.BytesIO()
    pdf.save(out)
    with pikepdf.open(io.BytesIO(out.getvalue())) as saved:
        first = bytes(saved.trailer.ID[0])
    once, twice = (redact(out.getvalue(), {1: [WORLD]}).pdf for _ in range(2))
    assert once == twice
    with pikepdf.open(io.BytesIO(once)) as saved:
        assert first not in [bytes(v) for v in saved.trailer.ID]


def test_an_earlier_version_kept_in_the_file_is_gone():
    """An edited PDF can carry the page as it was before the edit."""
    out = io.BytesIO()
    pikepdf.open(io.BytesIO(pdf_of(b"BT /F1 10 Tf 100 700 Td (Jane Example) Tj ET"))).save(
        out, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.generalized)
    old = out.getvalue()
    with pikepdf.open(io.BytesIO(old)) as pdf:
        num, gen = pdf.pages[0].obj.Contents.objgen
    start = len(old)
    body = b"\n%d %d obj\n<</Length %d>>\nstream\n%s\nendstream\nendobj\n" % (num, gen, len(HELLO), HELLO)
    size = old.count(b" obj")
    xref = b"xref\n%d 1\n%010d %05d n \ntrailer\n<</Size %d/Root 1 0 R/Prev %d>>\nstartxref\n%d\n%%%%EOF\n" % (
        num, start + 1, gen, size + 1, int(old.split(b"startxref")[1].split()[0]), start + len(body))
    data = old + body + xref
    assert found_values(data, ["Jane Example"]) and "Hello World" in text(data)
    assert found_values(redact(data, {}).pdf, ["Jane Example"]) == []


# --- must_not_remain ----------------------------------------------------------------

def test_a_word_left_on_a_page_with_no_box_is_an_error_that_does_not_say_the_word():
    data = pdf_of(HELLO, HELLO + JANE, HELLO)
    with pytest.raises(StillReadableError) as error:
        redact(data, {1: [WORLD]}, ["Jane Example"])
    assert error.value.pages == [2] and "Jane" not in str(error.value) and "2" in str(error.value)
    assert redact(data, {2: [JANE_BOX]}, ["Jane Example"]).report.pages[2].characters == 12


def test_a_word_left_outside_the_boxes_of_a_page_that_became_a_picture_is_an_error():
    """Nothing reads as text on such a page, but whoever looks at it sees the name."""
    data = pdf_of(CLIPPING + JANE)
    assert redact(data, {1: [WORLD]}).report.picture_pages == [1]
    with pytest.raises(StillReadableError) as error:
        redact(data, {1: [WORLD]}, ["Jane Example"])
    assert error.value.pages == [1]
    result = redact(data, {1: [WORLD, JANE_BOX]}, ["Jane Example", "World"])
    assert result.report.picture_pages == [1] and black(result.pdf, JANE_BOX)


def test_a_word_beyond_the_pages_edge_is_found_and_can_be_boxed():
    crop = lambda pdf, pages: pages[0].obj.__setitem__("/CropBox", Array([0, 650, 612, 792]))
    data = pdf_of(HELLO + JANE, keys=crop)
    assert still_readable(data, ["Jane Example"]) == {1: ["Jane Example"]}
    with pytest.raises(StillReadableError):
        redact(data, {}, ["Jane Example"])
    assert found_values(redact(data, {1: [JANE_BOX]}, ["Jane Example"]).pdf, ["Jane Example"]) == []


def test_the_words_must_be_a_list_with_no_blanks():
    with pytest.raises(TypeError):
        redact(pdf_of(HELLO), {}, "World")
    with pytest.raises(ValueError):
        redact(pdf_of(HELLO), {}, ["World", " "])


# --- redaction marks another program left unapplied ---------------------------------

def _marked(content: bytes, rect, *, keys=()) -> bytes:
    def add(pdf, pages):
        pages[0].obj.Annots = Array([pdf.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Redact,
                                                                  Rect=Array(list(rect)), F=4))])
        for key, value in keys:
            pages[0].obj[key] = value
    return pdf_of(content, keys=add)


def test_marks_are_applied_with_the_callers_boxes():
    result = redact(_marked(HELLO + JANE, JANE_BOX), {1: [WORLD]}, ["Jane Example", "World"])
    assert result.report.hidden["redaction_marks"] == 1 and result.report.pages[1].characters == 17
    assert text(result.pdf) == "Hello" and black(result.pdf, JANE_BOX) and black(result.pdf, WORLD)


def test_a_marked_page_that_becomes_a_picture_still_has_the_callers_boxes_in_place():
    """Were the marks applied first, the page would be a picture with its own
    coordinates, here moved by the crop, before the caller's box was used."""
    keys = [("/CropBox", Array([50, 300, 612, 792]))]
    result = redact(_marked(CLIPPING + JANE, (97, 690, 160, 712), keys=keys), {1: [JANE_BOX]}, ["Jane Example"])
    assert result.report.picture_pages == [1]
    px = drawn(result.pdf)
    x0, y0, x1, y1 = JANE_BOX
    assert (px[792 - y1 + 1:792 - y0 - 1, x0 - 50 + 1:x1 - 50 - 1] < 16).all()


# --- what is refused ----------------------------------------------------------------

@pytest.mark.parametrize("boxes", [
    {0: [WORLD]}, {2: [WORLD]}, {-1: [WORLD]}, {True: [WORLD]}, {"1": [WORLD]},
    {1: [(100, 100, 100, 200)]}, {1: [(200, 100, 100, 200)]}, {1: [(100, 200, 200, 100)]},
    {1: [(700, 100, 800, 200)]}, {1: [(100, -50, 200, 0)]}, {1: [(float("nan"), 0, 10, 10)]},
    {1: [(0, 0, float("inf"), 10)]}, {1: [(1, 2, 3)]}, {1: [("a", 2, 3, 4)]}, {1: [7]},
])
def test_a_box_that_cannot_be_meant_is_refused(boxes):
    with pytest.raises(BoxError):
        redact(pdf_of(HELLO), boxes)


def test_boxes_must_be_a_dict():
    with pytest.raises(TypeError):
        redact(pdf_of(HELLO), [WORLD])


def _locked(user: str) -> bytes:
    with pikepdf.open(io.BytesIO(pdf_of(HELLO))) as pdf:
        out = io.BytesIO()
        pdf.save(out, encryption=pikepdf.Encryption(owner="owner", user=user,
                                                    allow=pikepdf.Permissions(modify_other=False, extract=False)))
    return out.getvalue()


def test_a_pdf_that_needs_a_password_is_refused_and_one_only_locked_for_editing_is_not():
    for call in (lambda d: redact(d, {1: [WORLD]}), lambda d: still_readable(d, ["World"])):
        with pytest.raises(PasswordNeededError):
            call(_locked("secret"))
    result = redact(_locked(""), {1: [WORLD]}, ["World"])
    assert text(result.pdf) == "Hello"
    with pikepdf.open(io.BytesIO(result.pdf)) as pdf:
        assert not pdf.is_encrypted


@pytest.mark.parametrize("data", [b"", b"not a pdf", b"%PDF-1.7\n", b"%PDF-1.7\nJane Example\n%%EOF"])
def test_what_is_not_a_pdf_is_one_kind_of_error_that_quotes_nothing(data):
    for call in (lambda: redact(data, {}), lambda: still_readable(data, ["World"])):
        with pytest.raises(UnreadablePdfError) as error:
            call()
        assert "Jane" not in str(error.value)


def test_a_missing_file_is_the_usual_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        redact(tmp_path / "missing.pdf", {})


def test_a_picture_too_damaged_to_clean_is_an_error():
    def build(pdf, res):
        res["/XObject"] = Dictionary(Im1=pdf.make_stream(
            b"\xff\xd8 Jane Example, not a JPEG", Type=Name.XObject, Subtype=Name.Image, Width=4, Height=4,
            ColorSpace=Name.DeviceRGB, BitsPerComponent=8, Filter=Name.DCTDecode))
    with pytest.raises(HiddenDataError) as error:
        redact(pdf_of(HELLO + b" q 50 0 0 50 300 300 cm /Im1 Do Q", build=build), {1: [WORLD]})
    assert "Jane" not in str(error.value)


def test_an_unexpected_failure_is_the_packages_own_error_and_quotes_nothing(monkeypatch):
    def fails(data):
        raise KeyError("Jane Example")
    monkeypatch.setattr("pdf_expunge.redaction.finish_bytes", fails)
    with pytest.raises(PdfExpungeError) as error:
        redact(pdf_of(HELLO), {1: [WORLD]})
    assert "Jane" not in str(error.value) and "KeyError" in str(error.value)
    assert error.value.__suppress_context__


# --- someone else's program ---------------------------------------------------------

def test_a_pdf_the_caller_has_open_in_pdfium_stays_usable():
    mine = pdfium.PdfDocument(pdf_of(HELLO))
    page = mine[0]
    redact(pdf_of(CLIPPING), {1: [WORLD]})
    assert "Hello World" in page.get_textpage().get_text_range()


def test_the_callers_logging_is_left_as_it_was():
    log = logging.getLogger("pdfminer")
    before = log.level
    log.setLevel(logging.INFO)
    try:
        redact(pdf_of(HELLO), {1: [WORLD]})
        assert log.level == logging.INFO
    finally:
        log.setLevel(before)


@pytest.mark.parametrize("bad", [[-20, -30, "R00", 900], [0, 0, 612], "none"])
def test_a_page_box_that_is_not_four_numbers(bad):
    value = String(bad) if isinstance(bad, str) else Array([String(v) if isinstance(v, str) else v for v in bad])
    data = pdf_of(HELLO, HELLO, keys=lambda pdf, pages: pages[1].obj.update({"/CropBox": value, "/TrimBox": value}))
    result = redact(data, {1: [WORLD], 2: [WORLD]}, ["World"])
    assert result.report.picture_pages == [] and text(result.pdf, 1) == "Hello"
    # a page with no readable size is US Letter to every reader
    data = pdf_of(HELLO, keys=lambda pdf, pages: pages[0].obj.__setitem__("/MediaBox", value))
    assert text(redact(data, {1: [WORLD]}, ["World"]).pdf) == "Hello"


def test_one_page_whose_instructions_cannot_be_read_is_a_picture_and_the_rest_are_not():
    data = pdf_of(HELLO + b" \x8d\xa2 0 0 m", HELLO)
    result = redact(data, {1: [WORLD], 2: [WORLD]}, ["World"])
    assert result.report.pages[1].reasons == ("not removed: drawing instructions that cannot be read",)
    assert text(result.pdf, 0) == "" and black(result.pdf, WORLD)
    assert text(result.pdf, 1) == "Hello" and not result.report.pages[2].became_picture


def _named_in_gbk(content: bytes, build) -> bytes:
    """A file whose names starting ZZ start with two bytes of GBK instead, as
    older Chinese programs write the names of fonts and forms."""
    out = io.BytesIO()
    with pikepdf.open(io.BytesIO(pdf_of(content, build=build))) as pdf:
        pdf.save(out, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.generalized)
    return out.getvalue().replace(b"/ZZ", b"/\xcb\xce")


def test_a_font_named_in_gbk_keeps_its_page_as_text():
    def build(pdf, res):
        res["/Font"]["/ZZF1"] = pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.TrueType, BaseFont=Name.ZZHV, Encoding=Name.WinAnsiEncoding,
            FirstChar=32, LastChar=126, Widths=Array([500] * 95)))
    data = _named_in_gbk(b"BT /ZZF1 10 Tf 100 700 Td (Hello World) Tj ET", build)
    result = redact(data, {1: [(129, 695, 160, 712)]}, ["World"])
    assert not result.report.pages[1].became_picture and text(result.pdf) == "Hello"


def test_a_form_named_in_gbk_makes_its_page_a_picture():
    def build(pdf, res):
        res["/XObject"] = Dictionary({"/ZZX1": pdf.make_stream(
            HELLO, Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 612, 792]), Resources=res)})
    result = redact(_named_in_gbk(b"/ZZX1 Do", build), {1: [WORLD]}, ["World"])
    assert result.report.pages[1].became_picture and black(result.pdf, WORLD)


def test_a_boxed_word_in_a_font_without_widths_is_not_a_false_alarm():
    """pdfminer has every letter of such a font at the first one's place."""
    data = pdf_of(b"BT /F9 10 Tf 100 700 Td (Hello World) Tj ET", build=lambda pdf, res: res["/Font"].__setitem__(
        "/F9", Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Unheard)))
    result = redact(data, {1: [WORLD]}, ["World"])
    assert result.report.picture_pages == [1] and black(result.pdf, WORLD)


def test_a_very_large_page_is_drawn_coarser_not_refused():
    data = sized((14400, 14400))
    with pikepdf.open(io.BytesIO(data)) as pdf:
        pdf.pages[0].Contents = pdf.make_stream(CLIPPING)
        out = io.BytesIO()
        pdf.save(out)
    result = redact(out.getvalue(), {1: [WORLD]})
    assert result.report.picture_pages == [1]
    with pikepdf.open(io.BytesIO(result.pdf)) as pdf:
        image = pdf.pages[0].Resources.XObject.ExpungePage
        assert int(image.Width) * int(image.Height) < 51_000_000
        assert [float(v) for v in pdf.pages[0].mediabox] == [0, 0, 14400, 14400]


# --- damaged and random files -------------------------------------------------------

FIXTURES = Path(__file__).parent / "fixtures"
FUZZED = {"made up": pdf_of(HELLO + JANE, HELLO), "chrome": (FIXTURES / "pdf_producers" / "chrome.pdf").read_bytes(),
          "turned": (FIXTURES / "pdf_record" / "turned.pdf").read_bytes(),
          "comments": (FIXTURES / "pdf_record" / "comments.pdf").read_bytes()}


def damaged(data: bytes, rng: random.Random) -> bytes:
    out = bytearray(data)
    kind = rng.randrange(5)
    if kind == 0:                                      # cut short
        return bytes(out[:rng.randrange(1, len(out))])
    if kind == 1:                                      # a piece missing
        at = rng.randrange(len(out))
        del out[at:at + rng.randrange(1, 400)]
    elif kind == 2:                                    # a piece twice
        at = rng.randrange(len(out))
        out[at:at] = out[at:at + rng.randrange(1, 400)]
    else:                                              # bytes changed
        for _ in range(rng.choice((1, 5, 40))):
            out[rng.randrange(len(out))] = rng.randrange(256)
    return bytes(out)


@pytest.mark.parametrize("name", FUZZED)
def test_a_damaged_file_gives_a_clean_pdf_or_a_clear_error(name):
    """The whole of page 1 is boxed: a PDF that comes back must have nothing
    readable there, by either reader."""
    rng = random.Random(name)
    good = 0
    for _ in range(60):
        data = damaged(FUZZED[name], rng)
        try:
            result = redact(data, {1: [(0, 0, 2000, 2000)]})
        except PdfExpungeError as error:
            assert "Marisol" not in str(error) and "Jane" not in str(error)
            continue
        good += 1
        with pdfium.PdfDocument(result.pdf) as pdf:
            assert pdf[0].get_textpage().get_text_range().strip() == ""
        with pdfplumber.open(io.BytesIO(result.pdf)) as pdf:
            assert "".join(c["text"] for c in pdf.pages[0].chars).strip() == ""
    assert good


def test_a_page_of_random_drawing_instructions_never_keeps_what_is_boxed():
    """Valid files with odd contents: saves, moves, turns, spacing and forms at random."""
    rng = random.Random(7)
    bits = [b"q", b"Q", b"BT", b"ET", b"1 0 0 1 5 -5 cm", b"0.9 0.1 -0.1 0.9 0 0 cm", b"/F1 12 Tf", b"/F2 9 Tf", b"3 Tr",
            b"0 Tr", b"7 Tr", b"2 Tc", b"5 Tw", b"80 Tz", b"14 TL", b"T*", b"40 -20 Td", b"1 0 0 1 200 500 Tm",
            b"(Jane Example) Tj", b"[(Jane) -200 (Example)] TJ", b"(Jane Example) '", b"100 100 50 50 re f",
            b"10 10 m 300 300 l S", b"0 0 400 700 re W n", b"/Nothing Do", b"/Span <</ActualText (Jane Example)>> BDC",
            b"EMC", b"<0003000400FF> Tj"]
    for _ in range(80):
        content = b" ".join([b"BT /F1 10 Tf 100 700 Td (Jane Example) Tj ET", *rng.choices(bits, k=rng.randrange(1, 40))])
        try:
            result = redact(pdf_of(content), {1: [(-5000, -5000, 5000, 5000)]}, ["Jane Example"])
        except PdfExpungeError:
            continue
        assert found_values(result.pdf, ["Jane Example"]) == [], content


# --- the command line ---------------------------------------------------------------

def test_the_command_line(tmp_path, capsys):
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    data = pdf_of(HELLO + JANE, CLIPPING)
    source.write_bytes(data)
    boxes = ["--box", "1,95,595,180,612", "--box", "2,127.5,695,160,712"]
    assert main(["redact", str(source), str(output), *boxes, "--must-not-remain", "Jane Example"]) == 0
    said = capsys.readouterr().out
    assert "page 1: 12 characters removed" in said and "page 2: now a picture" in said
    assert text(output.read_bytes()) == "Hello World" and source.read_bytes() == data


def test_the_command_line_overwrites_nothing(tmp_path, capsys):
    source, other = tmp_path / "in.pdf", tmp_path / "other.pdf"
    data = pdf_of(HELLO)
    source.write_bytes(data)
    other.write_bytes(b"mine")
    for output in (source, other):
        assert main(["redact", str(source), str(output)]) == 2
    assert source.read_bytes() == data and other.read_bytes() == b"mine"
    assert "never overwritten" in capsys.readouterr().err


def test_the_command_line_writes_nothing_when_a_word_remains_or_a_box_is_wrong(tmp_path, capsys):
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    source.write_bytes(pdf_of(HELLO + JANE))
    assert main(["redact", str(source), str(output), "--must-not-remain", "Jane Example"]) == 1
    assert "Jane" not in capsys.readouterr().err
    assert main(["redact", str(source), str(output), "--box", "9,1,1,5,5"]) == 2
    with pytest.raises(SystemExit):
        main(["redact", str(source), str(output), "--box", "1,2,3"])
    assert not output.exists()


def test_everything_public_is_there():
    assert all(hasattr(pdf_expunge, name) for name in pdf_expunge.__all__)
    assert issubclass(BoxError, ValueError)
