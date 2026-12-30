"""Made-up PDFs, one for each kind of data a PDF keeps off its pages, and a
search of a file's saved bytes for what must be gone.

Each file shows ON_PAGE on its page and hides VALUES[kind] in one kind of
place. Made with pikepdf.
"""
from __future__ import annotations

import io
import re
import unicodedata

import pikepdf
from pikepdf import Array, Dictionary, Name, String

KINDS = ("comments", "replies", "form fields", "bookmarks", "attachments", "document properties", "XMP",
         "picture metadata", "JavaScript", "tagged structure", "thumbnails", "redaction marks")
# places a list of catalog entries to remove would not name
MORE_KINDS = ("associated files", "signature data", "named destinations", "other catalog and page data")
# what each file hides, and so what must be gone afterwards; the page shows ON_PAGE
ON_PAGE = "Dorothea Quillfeather"
VALUES = {
    "comments": ["Ambrose Kettleby", "Hyacinth Morrow"],
    "replies": ["Ambrose Kettleby", "Ottoline Brack"],
    "form fields": ["Cressida Fenwright", "cfenwright@example.org", "Ἀλέξανδρος Πάππας"],
    "bookmarks": ["Barnaby Ostrander", "https://example.org/?id=880011"],
    "attachments": ["Peregrine Lusk", "Transcript of Peregrine Lusk"],
    "document properties": ["Wilhelmina Corrie", "Thaddeus Pell"],
    "XMP": ["Rosalind Achterberg"],
    "picture metadata": ["Ignatius Fairweather", "Seraphina Dole"],
    "JavaScript": ["Leopold Vane", "lvane@example.org"],
    "tagged structure": ["Marguerite Sallow", "Alaric Thorne"],
    "thumbnails": [],
    "redaction marks": ["Evangeline Strand", "Cornelius Brandt"],
    "associated files": ["Octavia Marlowe", "078-05-1120", "omarlowe@example.org", "Lysander Crewe"],
    "signature data": ["Benedict Harrow", "bharrow@example.org", "Registrar's Office, Room 114"],
    "named destinations": ["Transcript of Clementine Royce", "Winifred Aldous"],
    "other catalog and page data": ["Phineas Calloway", "Isadora Vance"],
}


def _font(pdf):
    return pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica,
                                        Encoding=Name.WinAnsiEncoding))


def _page(pdf, font, lines: list[str], extra: bytes = b""):
    body = [b"BT /F1 11 Tf 72 720 Td 16 TL"]
    for i, line in enumerate(lines):
        esc = line.encode("cp1252").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        body.append((b"(%s) Tj" if i == 0 else b"T* (%s) Tj") % esc)
    body.append(b"ET")
    page = pikepdf.Page(Dictionary(Type=Name.Page, MediaBox=Array([0, 0, 612, 792]),
                                   Resources=Dictionary(Font=Dictionary(F1=font)),
                                   Contents=pdf.make_stream(b"\n".join(body) + b"\n" + extra)))
    pdf.pages.append(page)
    return pdf.pages[-1]


def _form_drawing(pdf, font, text: str, w=300, h=20):
    esc = text.encode("cp1252").replace(b"(", b"\\(").replace(b")", b"\\)")
    return pdf.make_stream(b"q BT /F1 11 Tf 0 g 2 6 Td (%s) Tj ET Q" % esc, Type=Name.XObject, Subtype=Name.Form,
                           BBox=Array([0, 0, w, h]), Resources=Dictionary(Font=Dictionary(F1=font)))


def make(kind: str, *, utf8: bool = False) -> bytes:
    """One made-up file of `kind`. `utf8`: a PDF 2.0 file whose text strings
    are UTF-8 (with its byte order mark) rather than PDFDocEncoding or UTF-16."""
    pdf = pikepdf.new()
    def text(value: str) -> String:
        return String(b"\xef\xbb\xbf" + value.encode()) if utf8 else String(value)
    font = _font(pdf)
    v = VALUES[kind]
    lines = [f"Applicant: {ON_PAGE}", "This line stays.", "A third line, also kept."]
    if kind == "redaction marks":
        lines = [f"Marked: {v[0]}", "This line stays.", f"Also marked: {v[1]}"]
    page = _page(pdf, font, lines)
    obj = page.obj
    if kind in ("comments", "replies"):
        note = pdf.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Text, Rect=Array([540, 700, 560, 720]),
                                            Contents=text(f"Call {v[0]}"), T=text(v[0]), F=4, P=obj))
        popup = pdf.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Popup, Rect=Array([560, 600, 760, 700]),
                                             Parent=note, P=obj))
        note.Popup = popup
        annots = [note, popup]
        if kind == "comments":
            annots.append(pdf.make_indirect(Dictionary(
                Type=Name.Annot, Subtype=Name.FreeText, Rect=Array([72, 500, 372, 520]), F=4, P=obj,
                Contents=text(f"Checked by {v[1]}"), DA=String("/F1 11 Tf 0 g"),
                AP=Dictionary(N=_form_drawing(pdf, font, f"Checked by {v[1]}")))))
        else:
            annots.append(pdf.make_indirect(Dictionary(
                Type=Name.Annot, Subtype=Name.Text, Rect=Array([540, 676, 560, 696]), F=4, IRT=note, P=obj,
                Contents=text(f"Done, says {v[1]}"), T=text(v[1]))))
        obj.Annots = Array(annots)
    elif kind == "form fields":
        widgets = []
        for i, (name, value, drawn) in enumerate([("name", v[0], True), ("email", v[1], False),
                                                  ("greek", v[2], False)]):
            w = Dictionary(Type=Name.Annot, Subtype=Name.Widget, FT=Name.Tx, T=text(name), V=text(value),
                           Rect=Array([160, 400 - 30 * i, 460, 420 - 30 * i]), F=4, DA=String("/F1 11 Tf 0 g"), P=obj)
            if drawn:
                w.AP = Dictionary(N=_form_drawing(pdf, font, value))
            widgets.append(pdf.make_indirect(w))
        obj.Annots = Array(widgets)
        pdf.Root.AcroForm = Dictionary(Fields=Array(widgets), NeedAppearances=True, DA=String("/F1 11 Tf 0 g"),
                                       DR=Dictionary(Font=Dictionary(F1=font)))
    elif kind == "bookmarks":
        outlines = pdf.make_indirect(Dictionary(Type=Name.Outlines))
        first = pdf.make_indirect(Dictionary(Title=text(f"{v[0]} (880011)"), Parent=outlines,
                                             Dest=Array([obj, Name.Fit])))
        second = pdf.make_indirect(Dictionary(Title=text("Portal"), Parent=outlines, Prev=first,
                                              A=Dictionary(S=Name.URI, URI=text(v[1]))))
        first.Next = second
        outlines.First, outlines.Last, outlines.Count = first, second, 2
        pdf.Root.Outlines = outlines
        pdf.Root.PageMode = Name.UseOutlines
    elif kind == "attachments":
        def spec(name, data):
            ef = pdf.make_stream(data, Type=Name.EmbeddedFile)
            return pdf.make_indirect(Dictionary(Type=Name.Filespec, F=text(name), UF=text(name),
                                                EF=Dictionary(F=ef)))
        pdf.Root.Names = Dictionary(EmbeddedFiles=Dictionary(Names=Array([
            text(f"{v[0]}.txt"), spec(f"{v[0]}.txt", v[1].encode())])))
        obj.Annots = Array([pdf.make_indirect(Dictionary(
            Type=Name.Annot, Subtype=Name.FileAttachment, Rect=Array([500, 700, 520, 720]), F=4, P=obj,
            FS=spec(f"notes-{v[0]}.txt", f"Notes on {v[0]}".encode()), Contents=text(v[0])))])
    elif kind == "associated files":
        # a PDF/A-3 file: the roster is in the name tree AND listed as the
        # document's associated file; a second file hangs off the page alone,
        # a third off a picture
        def spec(name, data):
            ef = pdf.make_stream(data, Type=Name.EmbeddedFile, Subtype=Name("/text#2Fcsv"))
            return pdf.make_indirect(Dictionary(Type=Name.Filespec, F=text(name), UF=text(name),
                                                AFRelationship=Name.Source, EF=Dictionary(F=ef, UF=ef)))
        roster = spec(f"roster-{v[0]}.csv", f"name,ssn,email\n{v[0]},{v[1]},{v[2]}\n".encode())
        pdf.Root.Names = Dictionary(EmbeddedFiles=Dictionary(Names=Array([text("roster.csv"), roster])))
        pdf.Root.AF = Array([roster])
        obj.AF = Array([spec("page-notes.txt", f"Reviewed by {v[3]}".encode())])
        image = pdf.make_stream(b"\x80", Type=Name.XObject, Subtype=Name.Image, Width=1, Height=1,
                                ColorSpace=Name.DeviceGray, BitsPerComponent=8,
                                AF=Array([spec("picture-source.txt", f"Photo of {v[0]}".encode())]))
        obj.Resources.XObject = Dictionary(Im1=image)
        obj.Contents = pdf.make_stream(obj.Contents.read_bytes() + b"q 10 0 0 10 500 100 cm /Im1 Do Q\n")
    elif kind == "signature data":
        # a certifying signature: reached from the catalog's /Perms as well
        # as from the form, with the signer's details; and a /DSS of certificates
        sig = pdf.make_indirect(Dictionary(
            Type=Name.Sig, Filter=Name("/Adobe.PPKLite"), SubFilter=Name("/adbe.pkcs7.detached"),
            Name=text(v[0]), ContactInfo=text(v[1]), Location=text(v[2]), Reason=text(f"Approved by {v[0]}"),
            M=String("D:20260101120000Z"), ByteRange=Array([0, 10, 20, 30]),
            Contents=String(f"CN={v[0]}".encode() + b"\x00" * 16)))
        field = pdf.make_indirect(Dictionary(
            Type=Name.Annot, Subtype=Name.Widget, FT=Name.Sig, T=text("Signature1"), V=sig, F=132, P=obj,
            Rect=Array([0, 0, 0, 0])))
        obj.Annots = Array([field])
        pdf.Root.AcroForm = Dictionary(Fields=Array([field]), SigFlags=3)
        pdf.Root.Perms = Dictionary(DocMDP=sig)
        pdf.Root.DSS = pdf.make_indirect(Dictionary(Type=Name.DSS, Certs=Array([
            pdf.make_stream(f"certificate: CN={v[0]}, E={v[1]}".encode())])))
    elif kind == "named destinations":
        # names someone typed: in the name tree, and in the catalog's own
        # (PDF 1.1) list; a link goes to each, and so does the opening view
        where = Array([obj, Name.Fit])
        pdf.Root.Names = Dictionary(Dests=Dictionary(Names=Array([text(v[0]), Dictionary(D=where)])))
        pdf.Root.Dests = pdf.make_indirect(Dictionary({"/" + v[1].replace(" ", "#20"): where}))
        link = lambda **kw: pdf.make_indirect(Dictionary(
            Type=Name.Annot, Subtype=Name.Link, Rect=Array([72, 600, 200, 620]), P=obj, **kw))
        obj.Annots = Array([link(Dest=text(v[0])),
                            link(A=Dictionary(S=Name.GoTo, D=Name("/" + v[1].replace(" ", "#20")))),
                            link(Dest=text("a name nothing defines"))])
        pdf.Root.OpenAction = Dictionary(S=Name.GoTo, D=text(v[0]))
    elif kind == "other catalog and page data":
        # entries no list of things to remove ever named
        pdf.Root.Info = Dictionary(Author=text(v[0]))
        pdf.Root.CustomReviewer = text(v[0])
        pdf.Root.Names = Dictionary(IDS=Dictionary(Names=Array([text(v[1]), obj])))
        obj.ReviewedBy = text(v[1])
        obj.LastModified = String("D:20260101120000Z")
    elif kind == "document properties":
        pdf.trailer.Info = pdf.make_indirect(Dictionary(Title=text(f"Application of {v[0]}"),
                                                        Author=text(v[1]), Subject=text(v[0]),
                                                        Keywords=text(v[1])))
    elif kind == "XMP":
        xmp = (f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
               f'<rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:creator>{v[0]}</dc:creator>'
               f'</rdf:Description></rdf:RDF></x:xmpmeta>').encode()
        pdf.Root.Metadata = pdf.make_stream(xmp, Type=Name.Metadata, Subtype=Name.XML)
    elif kind == "picture metadata":
        from PIL import Image
        img = Image.new("RGB", (40, 30), (200, 180, 160))
        exif = Image.Exif()
        exif[0x013B] = v[0]                     # Artist
        exif[0x8298] = f"Taken for {v[1]}"      # Copyright
        buf = io.BytesIO()
        img.save(buf, "JPEG", exif=exif.tobytes())
        meta = pdf.make_stream(f"<x:xmpmeta><dc:creator>{v[1]}</dc:creator></x:xmpmeta>".encode(),
                               Type=Name.Metadata, Subtype=Name.XML)
        image = pdf.make_stream(buf.getvalue(), Type=Name.XObject, Subtype=Name.Image, Width=40, Height=30,
                                ColorSpace=Name.DeviceRGB, BitsPerComponent=8, Filter=Name.DCTDecode, Metadata=meta)
        obj.Resources.XObject = Dictionary(Im1=image)
        page.contents_add(pdf.make_stream(b"q 120 0 0 90 72 400 cm /Im1 Do Q"))
    elif kind == "JavaScript":
        js = pdf.make_indirect(Dictionary(S=Name.JavaScript, JS=text(f"app.alert('Welcome {v[0]}');")))
        pdf.Root.Names = Dictionary(JavaScript=Dictionary(Names=Array([String("hello"), js])))
        pdf.Root.OpenAction = Dictionary(S=Name.JavaScript, JS=text(f"this.submitForm('{v[1]}');"))
        obj.Annots = Array([pdf.make_indirect(Dictionary(
            Type=Name.Annot, Subtype=Name.Link, Rect=Array([72, 650, 300, 670]), P=obj,
            A=Dictionary(S=Name.JavaScript, JS=text(f"app.alert('{v[0]}');"))))])
    elif kind == "tagged structure":
        page.contents_add(pdf.make_stream(
            b"/Span <</ActualText (%s) /MCID 0>> BDC BT /F1 11 Tf 72 600 Td (alias) Tj ET EMC" % v[0].encode()))
        elem = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.Figure, Alt=text(f"Photo of {v[1]}"),
                                            ActualText=text(v[0]), Pg=obj, K=0))
        root = pdf.make_indirect(Dictionary(Type=Name.StructTreeRoot, K=Array([elem])))
        elem.P = root
        pdf.Root.StructTreeRoot = root
        pdf.Root.MarkInfo = Dictionary(Marked=True)
        obj.StructParents = 0
    elif kind == "thumbnails":
        obj.Thumb = pdf.make_stream(b"\x80" * (10 * 13), Width=10, Height=13, ColorSpace=Name.DeviceGray,
                                    BitsPerComponent=8)
    elif kind == "redaction marks":
        # two lines in one mark, the line between them not in it; overlay text that must never be drawn
        quads = []
        for y in (720, 688):
            quads += [72, y + 12, 300, y + 12, 72, y - 3, 300, y - 3]
        obj.Annots = Array([pdf.make_indirect(Dictionary(
            Type=Name.Annot, Subtype=Name.Redact, Rect=Array([72, 685, 300, 732]), QuadPoints=Array(quads),
            OverlayText=text(f"Removed for {v[1]}"), F=4, P=obj))])
    out = io.BytesIO()
    pdf.save(out, deterministic_id=True, min_version="2.0" if utf8 else "")
    return out.getvalue()


ESCAPE = re.compile(rb"\\([0-7]{1,3}|\r\n|[\r\n()\\nrtbf])")
ESCAPED = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f", b"\r\n": b"", b"\r": b"", b"\n": b""}


def _unescaped(m: re.Match) -> bytes:
    """A literal string's escape as the byte it stands for."""
    e = m.group(1)
    if e[:1].isdigit():
        return bytes([int(e, 8) & 0xFF])
    return ESCAPED.get(e, e)


def found_values(data: bytes, values: list[str]) -> list[str]:
    """The values still anywhere in the file: its raw bytes, and every
    object and stream with the streams decoded (generalised filters), as
    written and with literal-string escapes resolved; each value, composed
    and decomposed, searched as UTF-8 (PDF 2.0), UTF-16 either way round,
    PDFDocEncoding, Windows Latin-1 and hex."""
    hay = [data]
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for obj in pdf.objects:
            try:
                hay.append(obj.unparse() if not isinstance(obj, pikepdf.Stream) else obj.stream_dict.unparse())
                if isinstance(obj, pikepdf.Stream):
                    hay.append(obj.read_bytes())
            except pikepdf.PdfError:
                hay.append(obj.read_raw_bytes() if isinstance(obj, pikepdf.Stream) else b"")
    joined = b"\n".join(hay)
    joined += b"\n" + ESCAPE.sub(_unescaped, joined)
    left = []
    for value in values:
        forms = set()
        for text in {unicodedata.normalize("NFC", value), unicodedata.normalize("NFD", value)}:
            for codec in ("utf-8", "utf-16-be", "utf-16-le", "pdfdoc", "cp1252"):
                try:
                    forms.add(text.encode(codec))
                except (UnicodeEncodeError, LookupError):
                    pass
        forms |= {f.hex().encode() for f in list(forms)} | {f.hex().upper().encode() for f in list(forms)}
        if any(f in joined for f in forms):
            left.append(value)
    return left
