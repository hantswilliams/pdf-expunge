"""Hidden PDF data: the text a PDF keeps off its pages.

A PDF can carry names and IDs where no page shows them: bookmarks, comments
and their replies, form-field values, attachments, link addresses, page
labels, layer names, the tagged-PDF structure (alt text, copies of the text),
app-private data, the document properties, XMP and the pictures' metadata.

Three steps, on a file's bytes:

- `clean_bytes`, before the pages are redacted. Unapplied redaction marks are
  applied, attachments and bookmarks removed (a file that opened on its
  bookmarks opens on its pages), and comments and form fields flattened into
  the page: what they show becomes page content, redacted like the rest, and
  what they hide (a note's text, a field's value, replies) goes. Outside
  links, JavaScript and automatic actions, thumbnails, page-label text, the
  tagged structure, XFA, portfolio and app data are removed, and layers get
  plain names.
- `finish_bytes`, once the pages are redacted: the copies of text that tagged
  content keeps inside the page (`/ActualText`, `/Alt`, `/E`), the pictures'
  metadata, XMP, the document properties and the file's ID.
- `left`, on a written file: what is still in any of those places, by kind.
  Counts only, never values.

The catalog and each page are rebuilt from a short list of what a cleaned
file may keep (`CATALOG_KEEP`, `PAGE_KEEP`), not cleared of a list of what it
may not: an attachment listed under `/AF` as well as in the name tree, a
signature's name and certificates under `/Perms` and `/DSS`, and named
destinations (resolved into the links that use them first) all go, and `left`
finds any attached file or signature, wherever it hangs.

How some of it is done:

- Comments are every annotation that is not a link, a form field or a popup.
- A link is kept only when it goes somewhere in the file (a destination, or a
  GoTo or Named action). One with no action holds nothing and stays.
- qpdf draws a form field's value and every annotation that has a drawing
  into its page, and removes the rest. A field whose value qpdf cannot draw
  (it writes "?" for a character its font's encoding lacks) is removed rather
  than drawn wrong, and so is an annotation flagged Invisible, Hidden or
  NoView. Each one removed undrawn is counted (`not_drawn`).
- A redaction mark's area is its /QuadPoints when it has them, else its
  /Rect. Its overlay text is never drawn.
- Replies to a comment are removed with it, before anything else.
"""
from __future__ import annotations

import base64
import io
import re
import zlib
from collections import Counter

import pikepdf
from pikepdf import Array, Dictionary, Name, Stream

from .flatten import redact_pages
from .image_meta import strip_jp2, strip_jpeg, strip_jpeg_or_repair

# kinds removed outright, as recorded in `removed` (and described for people)
KIND_LABELS = {
    "javascript": "JavaScript",
    "actions": "automatic actions",
    "thumbnails": "page thumbnails",
    "tagged_structure": "tagged structure",
    "app_data": "app data",
    "portfolio": "portfolio",
    "form_data": "form data",
    "article_threads": "article threads",
    "web_capture": "web-capture data",
    "page_metadata": "page metadata",
    "signature_data": "signature data",
    "other_data": "other document data",
}
# counted things, in the order people read them
COUNT_LABELS = {
    "bookmarks": ("bookmark removed", "bookmarks removed"),
    "comments": ("comment flattened", "comments flattened"),
    "form_fields": ("form field flattened", "form fields flattened"),
    "attachments": ("attachment removed", "attachments removed"),
    "links": ("outside link removed", "outside links removed"),
    "page_labels": ("page label cleared", "page labels cleared"),
    "layers": ("layer renamed", "layers renamed"),
    "redaction_marks": ("unapplied redaction mark applied", "unapplied redaction marks applied"),
    "picture_metadata": ("picture's own data removed", "pictures' own data removed"),
    "tagged_text": ("tagged-text copy removed", "tagged-text copies removed"),
    "named_destinations": ("named destination removed", "named destinations removed"),
    # a comment or field with nothing it could draw
    "not_drawn": ("comment or field removed, nothing to draw", "comments or fields removed, nothing to draw"),
}

# catalog entries removed outright, with the kind they're recorded as
CATALOG_KEYS = {"StructTreeRoot": "tagged_structure", "MarkInfo": None,
                "Collection": "portfolio", "PieceInfo": "app_data", "Threads": "article_threads",
                "SpiderInfo": "web_capture", "URI": "actions", "AA": "actions"}
PAGE_KEYS = {"PieceInfo": "app_data", "AA": "actions", "Metadata": "page_metadata",
             "B": "article_threads", "StructParents": None}
# What a cleaned file's catalog and pages may keep. Everything else goes,
# named above or not: a list of what to remove misses whatever the format
# adds next (/AF, a PDF 2.0 file's attachments; /Perms and /DSS, a
# signature's name and certificates).
CATALOG_KEEP = frozenset({"/Type", "/Version", "/Pages", "/PageLabels", "/PageLayout", "/PageMode",
                          "/OpenAction", "/ViewerPreferences", "/OCProperties", "/Lang", "/Metadata",
                          "/Extensions", "/OutputIntents"})
PAGE_KEEP = frozenset({"/Type", "/Parent", "/Resources", "/MediaBox", "/CropBox", "/BleedBox", "/TrimBox",
                       "/ArtBox", "/Rotate", "/Contents", "/Annots", "/UserUnit", "/Group", "/Tabs",
                       "/Trans", "/Dur", "/VP"})
# catalog entries outside that list, and the kind each is recorded as
# (anything else: "other_data")
SIGNATURE_KEYS = ("/Perms", "/DSS")
# an action that runs code, opens a web address or file, or sends the form
OUTSIDE_ACTIONS = ("/JavaScript", "/URI", "/Launch", "/GoToR", "/GoToE", "/SubmitForm",
                   "/ImportData", "/Rendition")

# the copies of text tagged content keeps in a page: a key, then a string
# (literal, with one level of nested parentheses, or hex). A deeper string
# isn't matched, stays, and `left` reports it, so the file fails its check.
_STRING = rb"(?:\((?:\\.|[^\\()]|\((?:\\.|[^\\()])*\))*\)|<[0-9A-Fa-f\s]*>)"
TAGGED_TEXT = re.compile(rb"/(?:ActualText|Alt|E)\s*" + _STRING)
TAGGED_KEYS = re.compile(rb"/(?:ActualText|Alt|E)\s*[(<]")
PLAIN_LAYER = re.compile(r"Layer \d+")

NOT_COMMENTS = ("/Link", "/Widget", "/Popup")
INTERNAL_ACTIONS = ("/GoTo", "/Named")
UNSEEN = 1 | 2 | 32     # an annotation's Invisible, Hidden and NoView flags
MAX_DEPTH = 64         # outline, name-tree and form nesting followed this deep, no further


def describe(counts: dict | None) -> str:
    """What was taken out, in words: "12 bookmarks removed, 2 comments
    flattened, JavaScript". Empty when nothing was."""
    counts = counts or {}
    parts = []
    for key, (one, many) in COUNT_LABELS.items():
        n = int(counts.get(key) or 0)
        if n:
            parts.append(f"{n} {one if n == 1 else many}")
    parts += [KIND_LABELS.get(k, k.replace("_", " ")) for k in counts.get("removed") or []]
    return ", ".join(parts)


def changed(counts: dict | None) -> bool:
    """Whether anything was taken out or rewritten (attachments included)."""
    counts = counts or {}
    return bool(counts.get("removed")) or any(
        int(counts.get(k) or 0) for k in COUNT_LABELS)


# ---- small readers -------------------------------------------------------------------

def _has(obj, key: str) -> bool:
    """The key is there with a value: one set to null counts as absent."""
    return isinstance(obj, (Dictionary, Stream)) and obj.get(key) is not None


def _get(obj, path: str):
    """`obj` followed down a path of keys, "Names/JavaScript"; None where it stops."""
    for key in path.split("/"):
        if not isinstance(obj, (Dictionary, Stream)) or f"/{key}" not in obj:
            return None
        obj = obj.get(f"/{key}")
    return obj


def _drop(obj, key: str) -> bool:
    if not _has(obj, key):
        return False
    del obj[key]
    return True


def _annots(page) -> list:
    return [a for a in (page.get("/Annots") or []) if isinstance(a, Dictionary)]


def _subtype(annot) -> str:
    return str(annot.get("/Subtype", ""))


def _field_type(widget) -> str:
    """A field's /FT, from its parents when it has none of its own."""
    node, depth = widget, 0
    while isinstance(node, Dictionary) and depth < MAX_DEPTH:
        if "/FT" in node:
            return str(node.FT)
        node, depth = node.get("/Parent"), depth + 1
    return ""


def _link_internal(link) -> bool | None:
    """True for a link to somewhere in the file, False for one that leaves
    it or runs something, None for one with no action at all."""
    if "/Dest" in link:
        return True
    action = link.get("/A")
    if not isinstance(action, Dictionary):
        return None
    return str(action.get("/S", "")) in INTERNAL_ACTIONS


def _outside_action(obj, key: str) -> bool:
    value = obj.get(key) if isinstance(obj, Dictionary) else None
    if not isinstance(value, Dictionary):
        return False
    text = value.unparse()
    return any(a.encode() in text for a in OUTSIDE_ACTIONS)


def _outline_items(pdf: pikepdf.Pdf) -> list:
    """Every bookmark, depth first."""
    out, seen = [], set()

    def walk(item, depth):
        while isinstance(item, Dictionary) and item.objgen not in seen and depth < MAX_DEPTH:
            seen.add(item.objgen)
            out.append(item)
            walk(item.get("/First"), depth + 1)
            item = item.get("/Next")
    walk(_get(pdf.Root, "Outlines/First"), 0)
    return out


def _tree_entries(node, key: str, depth: int = 0) -> list:
    """The values of a name tree (`key` "/Names") or number tree ("/Nums")."""
    if not isinstance(node, Dictionary) or depth > MAX_DEPTH:
        return []
    out = []
    pairs = node.get(key)
    if isinstance(pairs, Array):
        out += [pairs[i] for i in range(1, len(pairs), 2)]
    for kid in node.get("/Kids") or []:
        out += _tree_entries(kid, key, depth + 1)
    return out


def _is(obj, kind: str) -> bool:
    try:
        return isinstance(obj, (Dictionary, Stream)) and obj.get("/Type") == Name(kind)
    except (pikepdf.PdfError, ValueError, TypeError):
        return False


def _attached(pdf: pikepdf.Pdf) -> int:
    """How many attached files the file holds outside the two places with a
    count of their own (the name tree, a file-attachment comment): a file
    specification that embeds a file, wherever it hangs (/AF on the catalog,
    a page or a picture), or an embedded file with no specification."""
    own = [v for v in _tree_entries(_get(pdf.Root, "Names/EmbeddedFiles"), "/Names") if isinstance(v, Dictionary)]
    for page in pdf.pages:
        own += [a.FS for a in _annots(page.obj)
                if _subtype(a) == "/FileAttachment" and isinstance(a.get("/FS"), Dictionary)]
    counted = {spec.objgen for spec in own if spec.is_indirect}

    def files_of(spec) -> set:
        ef = spec.get("/EF")
        return {v.objgen for _, v in (ef.items() if isinstance(ef, Dictionary) else ()) if isinstance(v, Stream)}
    held = set().union(*(files_of(spec) for spec in own)) if own else set()
    specs = [o for o in pdf.objects if isinstance(o, Dictionary) and ("/EF" in o or _is(o, "/Filespec"))]
    for spec in specs:
        held |= files_of(spec)
    stray = sum(1 for o in pdf.objects if isinstance(o, Stream) and _is(o, "/EmbeddedFile") and o.objgen not in held)
    return sum(1 for spec in specs if spec.objgen not in counted) + stray


def _signatures(pdf: pikepdf.Pdf) -> int:
    """Signature data: the catalog's /Perms and /DSS, and any signature
    dictionary (the signer's name, place, reason, contact and certificate)."""
    n = sum(1 for key in SIGNATURE_KEYS if _has(pdf.Root, key))
    for obj in pdf.objects:
        if isinstance(obj, Dictionary) and (_is(obj, "/Sig") or _is(obj, "/DocTimeStamp") or _is(obj, "/DSS")
                                            or ("/ByteRange" in obj and "/Contents" in obj)):
            n += 1
    return n


def _named_dests(pdf: pikepdf.Pdf) -> dict[str, object]:
    """Every named destination: the name tree's, and the catalog's own
    (PDF 1.1). A name is text someone chose, a heading as often as not."""
    out: dict[str, object] = {}
    old = pdf.Root.get("/Dests")
    if isinstance(old, Dictionary):
        for key, value in old.items():
            out[str(key)] = value
            out[str(key).lstrip("/")] = value
    node = _get(pdf.Root, "Names/Dests")

    def walk(node, depth):
        if not isinstance(node, Dictionary) or depth > MAX_DEPTH:
            return
        pairs = node.get("/Names")
        if isinstance(pairs, Array):
            for i in range(0, len(pairs) - 1, 2):
                out[str(pairs[i])] = pairs[i + 1]
        for kid in node.get("/Kids") or []:
            walk(kid, depth + 1)
    walk(node, 0)
    return out


def _explicit(dest, table: dict):
    """A destination as a page and a place on it: `dest` itself when it
    already is one, what its name stands for when the name is known, else None."""
    if isinstance(dest, Array):
        return dest
    if isinstance(dest, (pikepdf.String, Name)):
        found = table.get(str(dest))
        if found is None:
            found = table.get(str(dest).lstrip("/"))
        if isinstance(found, Dictionary):
            found = found.get("/D")
        return found if isinstance(found, Array) else None
    return None


def _resolve_dests(pdf: pikepdf.Pdf) -> int:
    """Named destinations out: each link that goes to one goes to its page
    instead, and the names are dropped. -> how many names there were."""
    table = _named_dests(pdf)

    def fix(holder, key) -> None:
        dest = holder.get(key)
        if dest is None or isinstance(dest, Array):
            return
        target = _explicit(dest, table)
        if target is None:
            del holder[key]
        else:
            holder[key] = target

    for page in pdf.pages:
        for a in _annots(page.obj):
            fix(a, "/Dest")
            action = a.get("/A")
            if isinstance(action, Dictionary) and action.get("/S") == Name.GoTo:
                fix(action, "/D")
                if "/D" not in action:
                    del a["/A"]
    opening = pdf.Root.get("/OpenAction")
    if isinstance(opening, Dictionary) and opening.get("/S") == Name.GoTo:
        fix(opening, "/D")
        if "/D" not in opening:
            del pdf.Root["/OpenAction"]
    elif opening is not None and not isinstance(opening, (Array, Dictionary)):
        del pdf.Root["/OpenAction"]
    names = len({str(k).lstrip("/") for k in table})
    _drop(pdf.Root, "/Dests")
    if _get(pdf.Root, "Names/Dests") is not None:
        del pdf.Root.Names["/Dests"]
    return names


def _keep_only(pdf: pikepdf.Pdf, removed: set) -> None:
    """The catalog and each page down to what a cleaned file may keep
    (CATALOG_KEEP, PAGE_KEEP), and no associated-files list on anything.
    Records the kinds that went in `removed`."""
    cat = pdf.Root
    for key in [k for k in cat.keys() if k not in CATALOG_KEEP]:
        kind = CATALOG_KEYS.get(key.lstrip("/"), "other_data")
        if key in SIGNATURE_KEYS:
            kind = "signature_data"
        elif key in ("/Names", "/AF"):
            kind = None                 # counted: attachments, named destinations, JavaScript
        del cat[key]
        if kind:
            removed.add(kind)
    for page in pdf.pages:
        for key in [k for k in page.obj.keys() if k not in PAGE_KEEP]:
            kind = PAGE_KEYS.get(key.lstrip("/"), "other_data")
            del page.obj[key]
            if kind and key != "/AF":
                removed.add(kind)
    for obj in pdf.objects:
        if isinstance(obj, (Dictionary, Stream)) and "/AF" in obj:
            del obj["/AF"]


def _other_data(pdf: pikepdf.Pdf) -> int:
    """Catalog and page entries a cleaned file doesn't keep and no other
    kind counts."""
    known = {f"/{k}" for k in CATALOG_KEYS} | set(SIGNATURE_KEYS) | {"/Names", "/Dests", "/Outlines", "/AcroForm", "/AF"}
    n = sum(1 for k in pdf.Root.keys() if k not in CATALOG_KEEP and k not in known)
    names = pdf.Root.get("/Names")
    if isinstance(names, Dictionary):
        n += sum(1 for k in names.keys() if k not in ("/Dests", "/EmbeddedFiles", "/JavaScript"))
    page_known = {f"/{k}" for k in PAGE_KEYS} | {"/Thumb", "/AF"}
    for page in pdf.pages:
        n += sum(1 for k in page.obj.keys() if k not in PAGE_KEEP and k not in page_known)
    return n


def _ocgs(pdf: pikepdf.Pdf) -> list:
    ocgs = _get(pdf.Root, "OCProperties/OCGs")
    found = [o for o in (ocgs or []) if isinstance(o, Dictionary)]
    return sorted({o.objgen: o for o in found}.values(), key=lambda o: o.objgen)


def _content_streams(pdf: pikepdf.Pdf) -> list[Stream]:
    """Every page's content streams and the forms it lists, forms in forms
    too, each once."""
    out, seen = [], set()

    def add(stream):
        if isinstance(stream, Stream) and stream.objgen not in seen:
            seen.add(stream.objgen)
            out.append(stream)
            return True
        return False

    def forms(res, depth):
        xobjects = res.get("/XObject") if isinstance(res, Dictionary) else None
        for x in (xobjects.values() if isinstance(xobjects, Dictionary) else ()):
            if isinstance(x, Stream) and x.get("/Subtype") == Name.Form and add(x) and depth < MAX_DEPTH:
                forms(x.get("/Resources"), depth + 1)

    for page in pdf.pages:
        contents = page.obj.get("/Contents")
        for s in (contents if isinstance(contents, Array) else [contents]):
            add(s)
        forms(page.obj.get("/Resources"), 0)
    return out


def _xmp_left(pdf: pikepdf.Pdf) -> int:
    meta = pdf.Root.get("/Metadata")
    if meta is None:
        return 0
    if not isinstance(meta, Stream):
        return 1                      # a reference to something that isn't XMP
    try:
        return int(bool(meta.read_bytes().strip()))
    except pikepdf.PdfError:
        return 1


# ---- the reader ---------------------------------------------------------------------------

def left(pdf: pikepdf.Pdf) -> dict[str, int]:
    """What a written PDF still keeps off its pages, by kind."""
    found: Counter = Counter()
    cat = pdf.Root
    found["bookmarks"] += len(_outline_items(pdf))
    for page in pdf.pages:
        annots = _annots(page.obj)
        found["comments"] += sum(1 for a in annots if _subtype(a) not in NOT_COMMENTS)
        found["form_fields"] += sum(1 for a in annots if _subtype(a) == "/Widget")
        found["outside_links"] += sum(1 for a in annots if _subtype(a) == "/Link" and _link_internal(a) is False)
        for key, kind in PAGE_KEYS.items():
            if kind and _has(page.obj, f"/{key}"):
                found[kind] += 1
        if _has(page.obj, "/Thumb"):
            found["thumbnails"] += 1
    # an attached file wherever it hangs, not only in the name tree: /AF on
    # the catalog, a page or a picture keeps one reachable too
    found["attachments"] += len(_tree_entries(_get(cat, "Names/EmbeddedFiles"), "/Names")) + _attached(pdf)
    found["signature_data"] += _signatures(pdf)
    found["named_destinations"] += len({str(k).lstrip("/") for k in _named_dests(pdf)})
    found["other_data"] += _other_data(pdf)
    found["form_fields"] += _has(cat, "/AcroForm")
    found["page_labels"] += sum(1 for label in _tree_entries(cat.get("/PageLabels"), "/Nums")
                                if isinstance(label, Dictionary) and str(label.get("/P", "")))
    found["xmp"] += _xmp_left(pdf)
    for key, kind in CATALOG_KEYS.items():
        if kind and _has(cat, f"/{key}"):
            found[kind] += 1
    found["actions"] += _outside_action(cat, "/OpenAction")
    found["javascript"] += _get(cat, "Names/JavaScript") is not None
    found["layers"] += sum(1 for o in _ocgs(pdf) if not PLAIN_LAYER.fullmatch(str(o.get("/Name", ""))))
    found["tagged_text"] += sum(len(TAGGED_KEYS.findall(s.read_bytes())) for s in _content_streams(pdf))
    return {k: v for k, v in found.items() if v}


def left_in(data: bytes) -> dict[str, int]:
    with pikepdf.open(io.BytesIO(data)) as pdf:
        return left(pdf)


# ---- the writer: before the pages are read ------------------------------------------------

def _quads(mark) -> list[tuple[float, float, float, float]]:
    """A redaction mark's area in user space: one box per quadrilateral of
    /QuadPoints, else its /Rect."""
    quads = mark.get("/QuadPoints")
    if isinstance(quads, Array) and len(quads) >= 8 and len(quads) % 8 == 0:
        nums = [float(v) for v in quads]
        out = []
        for i in range(0, len(nums), 8):
            xs, ys = nums[i:i + 8:2], nums[i + 1:i + 8:2]
            out.append((min(xs), min(ys), max(xs), max(ys)))
        return out
    x0, y0, x1, y1 = (float(v) for v in mark.Rect)
    return [(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))]


def _fill(mark) -> bytes:
    """The paint operator for a mark's interior colour, black without one."""
    ic = mark.get("/IC")
    nums = [float(v) for v in ic] if isinstance(ic, Array) else []
    if len(nums) == 1:
        return b"%g g" % nums[0]
    if len(nums) == 3:
        return b"%g %g %g rg" % tuple(nums)
    if len(nums) == 4:
        return b"%g %g %g %g k" % tuple(nums)
    return b"0 g"


def _touches(rect, boxes) -> bool:
    try:
        x0, y0, x1, y1 = (float(v) for v in rect)
    except (TypeError, ValueError):
        return False
    x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
    return any(x0 < b[2] and b[0] < x1 and y0 < b[3] and b[1] < y1 for b in boxes)


def _remove_annots(page, drop) -> None:
    """Take the annotations `drop` says go out of the page, with their popups."""
    annots = page.get("/Annots")
    if not isinstance(annots, Array):
        return
    items = list(annots)
    gone = {k for k, a in enumerate(items) if isinstance(a, Dictionary) and drop(a)}
    if not gone:
        return
    # one written inside the list has no object number to know its popup by
    numbers = {items[k].objgen for k in gone if items[k].is_indirect}

    def popup_of_gone(a) -> bool:
        return (isinstance(a, Dictionary) and _subtype(a) == "/Popup" and isinstance(a.get("/Parent"), Dictionary)
                and a.Parent.objgen in numbers)
    page.Annots = Array([a for k, a in enumerate(items) if k not in gone and not popup_of_gone(a)])


def lift_marks(data: bytes) -> tuple[bytes, dict[int, list], int]:
    """The redaction marks never applied, taken off the pages for the caller
    to box with its own. `clean_bytes` would apply them by itself, but a page
    it had to make a picture of has another shape afterwards, and boxes meant
    for the page as it was would no longer be in the right place.
    -> (the file, the areas by page from 0, how many marks)."""
    boxes: dict[int, list] = {}
    marks = 0
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for i, page in enumerate(pdf.pages):
            found = [a for a in _annots(page.obj) if _subtype(a) == "/Redact"]
            if found:
                marks += len(found)
                boxes[i] = [box for mark in found for box in _quads(mark)]
                _remove_annots(page.obj, lambda a: _subtype(a) == "/Redact")
        if not marks:
            return data, {}, 0
        buf = io.BytesIO()
        pdf.save(buf)
    return buf.getvalue(), boxes, marks


def drop_annotations(data: bytes, boxes: dict[int, list]) -> bytes:
    """Links and other annotations that touch a box go with what is under it:
    a link holds its address, or says where the words were."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        before = after = 0
        for i, page_boxes in boxes.items():
            page = pdf.pages[i].obj
            before += len(_annots(page))
            _remove_annots(page, lambda a, b=page_boxes: _touches(a.get("/Rect"), b))
            after += len(_annots(page))
        if before == after:
            return data
        buf = io.BytesIO()
        pdf.save(buf)
    return buf.getvalue()


def _apply_marks(data: bytes) -> tuple[bytes, int]:
    """Redaction marks never applied: what is under each goes, by the
    redactor, and its area is painted. -> (the file, how many marks)."""
    boxes: dict[int, list] = {}
    fills: dict[int, list] = {}
    marks = 0
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for i, page in enumerate(pdf.pages):
            found = [a for a in _annots(page.obj) if _subtype(a) == "/Redact"]
            if not found:
                continue
            marks += len(found)
            for mark in found:
                for box in _quads(mark):
                    boxes.setdefault(i, []).append(box)
                    fills.setdefault(i, []).append((box, _fill(mark)))
            # links and comments over a mark go with what is under it
            _remove_annots(page.obj, lambda a, b=boxes[i]: _subtype(a) == "/Redact" or (
                _subtype(a) != "/Popup" and _touches(a.get("/Rect"), b)))
        if not marks:
            return data, 0
        buf = io.BytesIO()
        pdf.save(buf)
    out, results = redact_pages(buf.getvalue(), boxes)
    with pikepdf.open(io.BytesIO(out)) as pdf:
        for i, result in results.items():
            if result.flattened:
                continue                  # the picture has its boxes black already
            paint = b"".join(b"q %s %g %g %g %g re f Q\n" % (fill, x0, y0, x1 - x0, y1 - y0)
                             for (x0, y0, x1, y1), fill in fills[i])
            page = pdf.pages[i]
            page.contents_add(pdf.make_stream(b"q\n"), prepend=True)
            page.contents_add(pdf.make_stream(b"Q\n" + paint))
        buf = io.BytesIO()
        pdf.save(buf)
    return buf.getvalue(), marks


def _drawable(value: str, font) -> bool:
    """Whether qpdf can draw `value` in `font`: WinAnsi when the font says
    so, plain ASCII otherwise (it writes "?" for anything else)."""
    encoding = font.get("/Encoding") if isinstance(font, Dictionary) else None
    try:
        value.encode("cp1252" if encoding == Name.WinAnsiEncoding else "ascii")
    except UnicodeEncodeError:
        return False
    return True


def _field_font(widget, form):
    """The font a text field's /DA names, from the form's /DR."""
    da = None
    node, depth = widget, 0
    while isinstance(node, Dictionary) and da is None and depth < MAX_DEPTH:
        da = node.get("/DA")
        node, depth = node.get("/Parent"), depth + 1
    da = str(da if da is not None else form.get("/DA", ""))
    m = re.search(r"/([^\s/]+)\s+[\d.]+\s+Tf", da)
    return _get(form, f"DR/Font/{m.group(1)}") if m else None


def _field_value(widget):
    node, depth = widget, 0
    while isinstance(node, Dictionary) and depth < MAX_DEPTH:
        if "/V" in node:
            return node.V
        node, depth = node.get("/Parent"), depth + 1
    return None


def _flatten(pdf: pikepdf.Pdf) -> int:
    """Comments and form fields drawn into their pages; what cannot be
    drawn is removed. -> how many were removed undrawn (popups aside)."""
    form = pdf.Root.get("/AcroForm")
    redraw = isinstance(form, Dictionary) and bool(form.get("/NeedAppearances", False))
    undrawn = 0
    for page in pdf.pages:
        def wrong(a) -> bool:
            if _subtype(a) not in ("/Link", "/Popup") and int(a.get("/F", 0)) & UNSEEN:
                return True                 # never shown on screen: not drawn now either
            if _subtype(a) != "/Widget" or _field_type(a) not in ("/Tx", "/Ch"):
                return False
            if not redraw:
                return False                # its own drawing stays, or nothing, below
            value = _field_value(a)
            text = str(value) if isinstance(value, pikepdf.String) else ""
            return not _drawable(text, _field_font(a, form))
        before = len(_annots(page.obj))
        _remove_annots(page.obj, wrong)
        undrawn += before - len(_annots(page.obj))
    if redraw:
        for page in pdf.pages:
            for a in _annots(page.obj):
                # qpdf adds its drawing to an old one it does not recognise: the value would be there twice
                if _subtype(a) == "/Widget" and _field_type(a) in ("/Tx", "/Ch"):
                    _drop(a, "/AP")
        pdf.generate_appearance_streams()
    # what shows on screen only: a Hidden, Invisible or NoView one is removed
    # below, never drawn into the page
    pdf.flatten_annotations("screen")
    for page in pdf.pages:
        rest = [a for a in _annots(page.obj) if _subtype(a) != "/Link"]
        undrawn += sum(1 for a in rest if _subtype(a) != "/Popup")
        _remove_annots(page.obj, lambda a: _subtype(a) != "/Link")
    return undrawn


def clean_bytes(data: bytes, *, signature_objects: bool = False) -> tuple[bytes, dict]:
    """What a PDF keeps off its pages taken out, before the pages are read,
    on a file's bytes. Returns the cleaned file (`data` itself when nothing
    was taken out) and the counts, with `removed` (the kinds removed
    outright) and `signature_objects` (counted with the signatures)."""
    counts: Counter = Counter()
    removed: set[str] = set()
    data, marks = _apply_marks(data)
    if marks:
        counts["redaction_marks"] += marks
    with pikepdf.open(io.BytesIO(data)) as pdf:
        cat = pdf.Root
        flatten = False
        # every attached file, the ones only /AF lists too: counted now,
        # while a file-attachment comment still says which are its own
        counts["attachments"] += _attached(pdf)
        for page in pdf.pages:
            obj = page.obj
            if signature_objects:
                def signature(a) -> bool:
                    return _subtype(a) in ("/Ink", "/Stamp") or (_subtype(a) == "/Widget" and _field_type(a) == "/Sig")
                n = sum(1 for a in _annots(obj) if signature(a))
                _remove_annots(obj, signature)
                counts["signature_objects"] += n
            attached = sum(1 for a in _annots(obj) if _subtype(a) == "/FileAttachment")
            _remove_annots(obj, lambda a: _subtype(a) == "/FileAttachment")
            counts["attachments"] += attached
            comments = [a for a in _annots(obj) if _subtype(a) not in NOT_COMMENTS]
            fields = [a for a in _annots(obj) if _subtype(a) == "/Widget"]
            counts["comments"] += len(comments)
            counts["form_fields"] += len(fields)
            flatten = flatten or bool(comments or fields)
            # replies go, and what runs code from a comment or a field
            _remove_annots(obj, lambda a: "/IRT" in a)
            for a in _annots(obj):
                _drop(a, "/AA")
                action = a.get("/A")
                if isinstance(action, Dictionary) and action.get("/S") == Name.JavaScript:
                    del a["/A"]
            if _drop(obj, "/Thumb"):
                removed.add("thumbnails")
        files = _get(cat, "Names/EmbeddedFiles")
        counts["attachments"] += len(_tree_entries(files, "/Names"))
        if files is not None:
            del cat.Names["/EmbeddedFiles"]
        if _signatures(pdf):
            removed.add("signature_data")
        counts["bookmarks"] += len(_outline_items(pdf))
        _drop(cat, "/Outlines")
        if cat.get("/PageMode") == Name.UseOutlines:
            cat.PageMode = Name.UseNone
        if _get(cat, "Names/JavaScript") is not None:
            removed.add("javascript")
            del cat.Names["/JavaScript"]
        if flatten:
            undrawn = _flatten(pdf)
            if undrawn:
                counts["not_drawn"] += undrawn
        if _drop(cat, "/AcroForm"):
            removed.add("form_data")
        for page in pdf.pages:
            outside = sum(1 for a in _annots(page.obj) if _subtype(a) == "/Link" and _link_internal(a) is False)
            _remove_annots(page.obj, lambda a: _subtype(a) == "/Link" and _link_internal(a) is False)
            counts["links"] += outside
            for key, kind in PAGE_KEYS.items():
                if _drop(page.obj, f"/{key}") and kind:
                    removed.add(kind)
        for key, kind in CATALOG_KEYS.items():
            if _drop(cat, f"/{key}") and kind:
                removed.add(kind)
        if _outside_action(cat, "/OpenAction"):
            del cat["/OpenAction"]
            removed.add("actions")
        named = _resolve_dests(pdf)
        if named:
            counts["named_destinations"] += named
        _keep_only(pdf, removed)
        for label in _tree_entries(cat.get("/PageLabels"), "/Nums"):
            if isinstance(label, Dictionary) and str(label.get("/P", "")):
                counts["page_labels"] += 1
                del label["/P"]
                if "/S" not in label:
                    label.S = Name.D
        for i, ocg in enumerate(_ocgs(pdf), 1):
            if str(ocg.get("/Name", "")) != f"Layer {i}":
                ocg.Name = pikepdf.String(f"Layer {i}")
                counts["layers"] += 1
            _drop(ocg, "/Usage")
        default = _get(cat, "OCProperties/D")
        if isinstance(default, Dictionary):
            _drop(default, "/Name")
            _drop(default, "/Creator")
        out = {k: v for k, v in counts.items() if v}
        if removed:
            out["removed"] = sorted(removed)
        if not (changed(out) or out.get("signature_objects") or marks):
            return data, out
        buf = io.BytesIO()
        pdf.save(buf, deterministic_id=True)
        return buf.getvalue(), out


# ---- the writer: once the pages are redacted -------------------------------------------------

def _strip_tagged_text(pdf: pikepdf.Pdf) -> int:
    n = 0
    for stream in _content_streams(pdf):
        data = stream.read_bytes()
        if b"BDC" not in data or not TAGGED_KEYS.search(data):
            continue
        new, k = TAGGED_TEXT.subn(b"", data)
        if k:
            stream.write(new)
            n += k
    for obj in pdf.objects:
        if isinstance(obj, Dictionary):
            for key in ("/ActualText", "/Alt", "/E"):
                if isinstance(obj.get(key), pikepdf.String):
                    del obj[key]
                    n += 1
    return n


def _picture_code(pdf: pikepdf.Pdf, obj) -> tuple[object, bytes]:
    """A picture's own format (DCTDecode, JPXDecode or None) and its bytes in
    it: other filters may be wrapped round a JPEG."""
    filters = obj.get("/Filter")
    chain = list(filters) if isinstance(filters, Array) else [filters] if filters is not None else []
    if not chain or chain[-1] not in (Name.DCTDecode, Name.DCT, Name.JPXDecode):
        return None, b""
    raw = obj.read_raw_bytes()
    if len(chain) > 1:
        outer = pdf.make_stream(raw)
        outer["/Filter"] = Array(chain[:-1])
        parms = obj.get("/DecodeParms")
        if isinstance(parms, Array):
            outer["/DecodeParms"] = Array(list(parms)[:-1])
        raw = outer.read_bytes()
    return Name.JPXDecode if chain[-1] == Name.JPXDecode else Name.DCTDecode, raw


# how a JPEG inside a page's instructions may be wrapped, and how to wrap it again
_REWRAP = {
    "/A85": lambda b: base64.a85encode(b) + b"~>", "/ASCII85Decode": lambda b: base64.a85encode(b) + b"~>",
    "/AHx": lambda b: b.hex().encode() + b">", "/ASCIIHexDecode": lambda b: b.hex().encode() + b">",
    "/Fl": zlib.compress, "/FlateDecode": zlib.compress,
}


def _drawing_streams(pdf: pikepdf.Pdf) -> list[Stream]:
    """Every stream of drawing instructions: the pages', and every form,
    tiling pattern and Type3 glyph in the file, drawn or not."""
    found = {}
    for page in pdf.pages:
        if isinstance(page.obj.get("/Contents"), Array):
            page.contents_coalesce()         # an instruction may run from one part into the next
        if isinstance(page.obj.get("/Contents"), Stream):
            found[page.obj.Contents.objgen] = page.obj.Contents
    for obj in pdf.objects:
        if isinstance(obj, Stream) and (obj.get("/Subtype") == Name.Form or obj.get("/PatternType") == 1):
            found[obj.objgen] = obj
        elif isinstance(obj, Dictionary) and isinstance(obj.get("/CharProcs"), Dictionary):
            found.update((glyph.objgen, glyph) for glyph in obj.CharProcs.values() if isinstance(glyph, Stream))
    return list(found.values())


def _strip_inline_pictures(pdf: pikepdf.Pdf, stats: dict) -> None:
    """The same for JPEGs written into the drawing instructions themselves.
    Only the picture's own bytes change, filled up with zeros to the length
    they had, since the instructions may state it."""
    for stream in _drawing_streams(pdf):
        data = stream.read_bytes()
        if b"DCT" not in data:
            continue
        new = data
        for step in pikepdf.parse_content_stream(stream):
            if not isinstance(step, pikepdf.ContentStreamInlineImage):
                continue
            picture = step.iimage
            chain = [str(f) for f in picture.filters]
            if not chain or chain[-1] not in ("/DCT", "/DCTDecode"):
                continue
            stats["pictures"] += 1
            raw = picture._data._inline_image_raw_bytes()
            end = raw[-1:] if raw[-1:].isspace() else b""         # the space before EI
            raw = raw[:len(raw) - len(end)]
            try:
                jpeg = raw
                if len(chain) > 1:
                    outer = pdf.make_stream(raw)
                    outer["/Filter"] = Array([Name(f) for f in chain[:-1]])
                    jpeg = outer.read_bytes()
                clean, found = strip_jpeg(jpeg.rstrip())
                if not found.kinds:
                    continue
                clean = clean.ljust(len(jpeg), b"\0")
                for name in reversed(chain[:-1]):
                    clean = _REWRAP[name](clean)
                if raw not in new:
                    raise ValueError("picture not found in its instructions")
            except (ValueError, KeyError, pikepdf.PdfError):
                stats["unreadable"] += 1
                continue
            new = new.replace(raw, clean)
            stats["stripped"] += 1
            stats["gps"] += found.gps
        if new != data:
            stream.write(new)


def _strip_pictures(pdf: pikepdf.Pdf) -> dict:
    """Metadata out of every picture in a PDF (`image_meta`): each
    picture's XMP stream, a JPEG's own metadata segments and a JPEG 2000's
    boxes and comments, losslessly. One that can't be read well enough for
    that is counted `unreadable`: its metadata, if any, is still there."""
    stats = {"pictures": 0, "stripped": 0, "gps": 0, "unreadable": 0}
    for obj in list(pdf.objects):
        if not isinstance(obj, Stream) or obj.get("/Subtype") != Name.Image:
            continue
        stats["pictures"] += 1
        changed = _drop(obj, "/Metadata")
        try:
            kind, raw = _picture_code(pdf, obj)
            clean, found = ((raw, None) if kind is None else
                            strip_jp2(raw) if kind == Name.JPXDecode else strip_jpeg_or_repair(raw))
        except (ValueError, pikepdf.PdfError):
            stats["unreadable"] += 1
            kind, raw, clean, found = None, b"", b"", None
        if clean != raw:
            parms = obj.get("/DecodeParms")
            last = parms[-1] if isinstance(parms, Array) and len(parms) else parms
            obj.write(clean, filter=kind, decode_parms=last if isinstance(last, Dictionary) else None)
            changed = True
            if found is not None and found.gps:
                stats["gps"] += 1
        stats["stripped"] += changed
    _strip_inline_pictures(pdf, stats)
    return stats


def _clear_xmp(pdf: pikepdf.Pdf) -> None:
    """Every XMP stream unreferenced, so the save leaves it out."""
    for obj in [pdf.Root, *pdf.objects]:
        if isinstance(obj, (Dictionary, Stream)) and "/Metadata" in obj:
            meta = obj.get("/Metadata")
            if obj is pdf.Root or (isinstance(meta, Stream) and meta.get("/Type") == Name.Metadata):
                del obj["/Metadata"]


def finish_bytes(data: bytes) -> tuple[bytes, dict, dict]:
    """Once the pages are redacted: picture metadata out, the tagged-text
    copies out, the XMP, the document properties and the file's ID gone. The
    ID is made anew from the content: the original's would link the two files.
    -> (the file, the counts, the picture counts)."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        pictures = _strip_pictures(pdf)
        out: dict = {}
        tagged = _strip_tagged_text(pdf)
        if tagged:
            out["tagged_text"] = tagged
        _clear_xmp(pdf)
        if "/Info" in pdf.trailer:
            del pdf.trailer["/Info"]
        if "/ID" in pdf.trailer:
            del pdf.trailer["/ID"]
        buf = io.BytesIO()
        pdf.save(buf, deterministic_id=True)
        return buf.getvalue(), out, pictures
