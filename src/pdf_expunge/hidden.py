"""Hidden PDF data: the text a PDF keeps off its pages.

A PDF can carry names and IDs where no page shows them: bookmarks, comments
and their replies, form-field values, attachments, link addresses, page
labels, layer names, the tagged-PDF structure (alt text, copies of the text),
app-private data, the document properties, XMP and the images' metadata.

`redact()` calls three functions here, in this order, each on a file's bytes:

1. `clean_bytes`, before the pages are redacted. It removes what is listed
   above, except what step 2 handles. Comments and form fields are drawn
   into their page first, so what they show becomes page content and is
   redacted like the rest; what they hide (a note's text, a field's value,
   replies) is removed.
2. `finish_bytes`, once the pages are redacted. It removes the copies of
   text that tagged content keeps inside the page (`/ActualText`, `/Alt`,
   `/E`), the images' metadata, XMP, the document properties and the
   file's ID.
3. `left_in`, on the finished file. It counts what is still in any of those
   places, by kind. Counts only, never values. `redact()` raises
   `HiddenDataError` if it finds anything. (`left` is the same on a PDF that
   is already open.)

The catalog and each page are rebuilt from a short list of what a cleaned
file may keep (`CATALOG_KEEP`, `PAGE_KEEP`), not cleared of a list of what it
may not: an attachment listed under `/AF` as well as in the name tree, a
signature's name and certificates under `/Perms` and `/DSS`, and named
destinations (resolved into the links that use them first) are all removed,
and `left` finds any attached file or signature, wherever it hangs.

How some of it is done:

- Comments are every annotation that is not a link, a form field or a popup.
- A link is kept only when it leads somewhere in the file (a destination, or
  a GoTo or Named action). One with no action holds nothing and is kept.
- qpdf draws a form field's value and every annotation that has a drawing
  into its page, and removes the rest. A field whose value qpdf cannot draw
  (it writes "?" for a character its font's encoding lacks) is removed rather
  than drawn wrong, and so is an annotation flagged Invisible, Hidden or
  NoView. Each one removed undrawn is counted (`not_drawn`).
- A redaction mark's area is its /QuadPoints when it has them, else its
  /Rect. Its overlay text is never drawn.
- Replies to a comment are removed with it, before anything else.
- A file that opened on its bookmarks opens on its pages; layers get plain
  names.

Words used here: an "image" is an image inside the PDF; a "picture" is a
page that was replaced by an image (`pdf_expunge.flatten`). The public
report still says "picture" for an image in three names, which are kept:
`pictures_changed`, `pictures_removed` and the `picture_metadata` count.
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
# What a cleaned file's catalog and pages may keep. Everything else is removed,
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
    """What was removed, in words: "12 bookmarks removed, 2 comments
    flattened, JavaScript". Empty when nothing was."""
    counts = counts or {}
    parts = []
    for key, (one, many) in COUNT_LABELS.items():
        count = int(counts.get(key) or 0)
        if count:
            parts.append(f"{count} {one if count == 1 else many}")
    parts += [KIND_LABELS.get(kind, kind.replace("_", " ")) for kind in counts.get("removed") or []]
    return ", ".join(parts)


def changed(counts: dict | None) -> bool:
    """Whether anything was removed or rewritten (attachments included)."""
    counts = counts or {}
    return bool(counts.get("removed")) or any(
        int(counts.get(key) or 0) for key in COUNT_LABELS)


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
    """Delete `key` from `obj`; True when it was there with a value."""
    if not _has(obj, key):
        return False
    del obj[key]
    return True


def _annots(page) -> list:
    """The page's annotations that are dictionaries."""
    return [annotation for annotation in (page.get("/Annots") or []) if isinstance(annotation, Dictionary)]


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


def _is_outside_link(annotation) -> bool:
    """A link that leaves the file or runs something."""
    return _subtype(annotation) == "/Link" and _link_internal(annotation) is False


def _outside_action(obj, key: str) -> bool:
    """Whether the action under `key` runs code, opens a web address or file, or sends the form."""
    value = obj.get(key) if isinstance(obj, Dictionary) else None
    if not isinstance(value, Dictionary):
        return False
    text = value.unparse()
    return any(name.encode() in text for name in OUTSIDE_ACTIONS)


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


def _is(obj, type_name: str) -> bool:
    """Whether the object's /Type is `type_name`."""
    try:
        return isinstance(obj, (Dictionary, Stream)) and obj.get("/Type") == Name(type_name)
    except (pikepdf.PdfError, ValueError, TypeError):
        return False


def _attached(pdf: pikepdf.Pdf) -> int:
    """How many attached files the file holds outside the two places with a
    count of their own (the name tree, a file-attachment comment): a file
    specification that embeds a file, wherever it hangs (/AF on the catalog,
    a page or an image), or an embedded file with no specification."""
    own_specs = [value for value in _tree_entries(_get(pdf.Root, "Names/EmbeddedFiles"), "/Names")
                 if isinstance(value, Dictionary)]
    for page in pdf.pages:
        own_specs += [annotation.FS for annotation in _annots(page.obj)
                if _subtype(annotation) == "/FileAttachment" and isinstance(annotation.get("/FS"), Dictionary)]
    counted = {spec.objgen for spec in own_specs if spec.is_indirect}

    def files_of(spec) -> set:
        embedded = spec.get("/EF")
        if not isinstance(embedded, Dictionary):
            return set()
        return {value.objgen for _, value in embedded.items() if isinstance(value, Stream)}
    held = set().union(*(files_of(spec) for spec in own_specs)) if own_specs else set()
    specs = [obj for obj in pdf.objects if isinstance(obj, Dictionary) and ("/EF" in obj or _is(obj, "/Filespec"))]
    for spec in specs:
        held |= files_of(spec)
    stray = sum(1 for obj in pdf.objects
                if isinstance(obj, Stream) and _is(obj, "/EmbeddedFile") and obj.objgen not in held)
    return sum(1 for spec in specs if spec.objgen not in counted) + stray


def _signatures(pdf: pikepdf.Pdf) -> int:
    """Signature data: the catalog's /Perms and /DSS, and any signature
    dictionary (the signer's name, place, reason, contact and certificate)."""
    count = sum(1 for key in SIGNATURE_KEYS if _has(pdf.Root, key))
    for obj in pdf.objects:
        if isinstance(obj, Dictionary) and (_is(obj, "/Sig") or _is(obj, "/DocTimeStamp") or _is(obj, "/DSS")
                                            or ("/ByteRange" in obj and "/Contents" in obj)):
            count += 1
    return count


def _named_dests(pdf: pikepdf.Pdf) -> dict[str, object]:
    """Every named destination: the name tree's, and the catalog's own
    (PDF 1.1). A name is text someone chose, a heading as often as not."""
    out: dict[str, object] = {}
    catalog_dests = pdf.Root.get("/Dests")
    if isinstance(catalog_dests, Dictionary):
        for key, value in catalog_dests.items():
            out[str(key)] = value
            out[str(key).lstrip("/")] = value
    node = _get(pdf.Root, "Names/Dests")

    def walk(node, depth):
        if not isinstance(node, Dictionary) or depth > MAX_DEPTH:
            return
        pairs = node.get("/Names")
        if isinstance(pairs, Array):
            for index in range(0, len(pairs) - 1, 2):
                out[str(pairs[index])] = pairs[index + 1]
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
    """Named destinations removed: each link that leads to one leads to its
    page instead, and the names are dropped. -> how many names there were."""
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
        for annotation in _annots(page.obj):
            fix(annotation, "/Dest")
            action = annotation.get("/A")
            if isinstance(action, Dictionary) and action.get("/S") == Name.GoTo:
                fix(action, "/D")
                if "/D" not in action:
                    del annotation["/A"]
    opening = pdf.Root.get("/OpenAction")
    if isinstance(opening, Dictionary) and opening.get("/S") == Name.GoTo:
        fix(opening, "/D")
        if "/D" not in opening:
            del pdf.Root["/OpenAction"]
    elif opening is not None and not isinstance(opening, (Array, Dictionary)):
        del pdf.Root["/OpenAction"]
    names = len({str(name).lstrip("/") for name in table})
    _drop(pdf.Root, "/Dests")
    if _get(pdf.Root, "Names/Dests") is not None:
        del pdf.Root.Names["/Dests"]
    return names


def _keep_only(pdf: pikepdf.Pdf, removed: set) -> None:
    """The catalog and each page down to what a cleaned file may keep
    (CATALOG_KEEP, PAGE_KEEP), and no associated-files list on anything.
    Records the kinds that were removed in `removed`."""
    catalog = pdf.Root
    for key in [name for name in catalog.keys() if name not in CATALOG_KEEP]:
        kind = CATALOG_KEYS.get(key.lstrip("/"), "other_data")
        if key in SIGNATURE_KEYS:
            kind = "signature_data"
        elif key in ("/Names", "/AF"):
            kind = None                 # counted: attachments, named destinations, JavaScript
        del catalog[key]
        if kind:
            removed.add(kind)
    for page in pdf.pages:
        for key in [name for name in page.obj.keys() if name not in PAGE_KEEP]:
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
    known = ({f"/{key}" for key in CATALOG_KEYS} | set(SIGNATURE_KEYS)
             | {"/Names", "/Dests", "/Outlines", "/AcroForm", "/AF"})
    count = sum(1 for key in pdf.Root.keys() if key not in CATALOG_KEEP and key not in known)
    names = pdf.Root.get("/Names")
    if isinstance(names, Dictionary):
        count += sum(1 for key in names.keys() if key not in ("/Dests", "/EmbeddedFiles", "/JavaScript"))
    page_known = {f"/{key}" for key in PAGE_KEYS} | {"/Thumb", "/AF"}
    for page in pdf.pages:
        count += sum(1 for key in page.obj.keys() if key not in PAGE_KEEP and key not in page_known)
    return count


def _ocgs(pdf: pikepdf.Pdf) -> list:
    """The file's layers (optional content groups), each once, in a fixed order."""
    ocgs = _get(pdf.Root, "OCProperties/OCGs")
    found = [ocg for ocg in (ocgs or []) if isinstance(ocg, Dictionary)]
    return sorted({ocg.objgen: ocg for ocg in found}.values(), key=lambda ocg: ocg.objgen)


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

    def add_forms(resources, depth):
        xobjects = resources.get("/XObject") if isinstance(resources, Dictionary) else None
        for xobject in (xobjects.values() if isinstance(xobjects, Dictionary) else ()):
            is_form = isinstance(xobject, Stream) and xobject.get("/Subtype") == Name.Form
            if is_form and add(xobject) and depth < MAX_DEPTH:
                add_forms(xobject.get("/Resources"), depth + 1)

    for page in pdf.pages:
        contents = page.obj.get("/Contents")
        for stream in (contents if isinstance(contents, Array) else [contents]):
            add(stream)
        add_forms(page.obj.get("/Resources"), 0)
    return out


def _xmp_left(pdf: pikepdf.Pdf) -> int:
    """1 when the catalog still holds XMP metadata, else 0."""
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

def bookmark_titles(pdf: pikepdf.Pdf) -> list[str]:
    """Every bookmark's title, in the order the outline lists them."""
    return [str(item.get("/Title", "")) for item in _outline_items(pdf)]


def document_properties(pdf: pikepdf.Pdf) -> dict[str, str]:
    """The document properties: title, author, subject, keywords, creator
    and producer, each "" when the PDF does not give it."""
    info = pdf.trailer.get("/Info")
    if not isinstance(info, Dictionary):
        return {}
    return {key: str(info.get(f"/{key.capitalize()}", "")) for key in
            ("title", "author", "subject", "keywords", "creator", "producer")}


def left(pdf: pikepdf.Pdf) -> dict[str, int]:
    """What a written PDF still keeps off its pages, by kind."""
    found: Counter = Counter()
    catalog = pdf.Root
    found["bookmarks"] += len(_outline_items(pdf))
    for page in pdf.pages:
        annotations = _annots(page.obj)
        found["comments"] += sum(1 for annotation in annotations if _subtype(annotation) not in NOT_COMMENTS)
        found["form_fields"] += sum(1 for annotation in annotations if _subtype(annotation) == "/Widget")
        found["outside_links"] += sum(1 for annotation in annotations if _is_outside_link(annotation))
        for key, kind in PAGE_KEYS.items():
            if kind and _has(page.obj, f"/{key}"):
                found[kind] += 1
        if _has(page.obj, "/Thumb"):
            found["thumbnails"] += 1
    # an attached file wherever it hangs, not only in the name tree: /AF on
    # the catalog, a page or an image keeps one reachable too
    found["attachments"] += len(_tree_entries(_get(catalog, "Names/EmbeddedFiles"), "/Names")) + _attached(pdf)
    found["signature_data"] += _signatures(pdf)
    found["named_destinations"] += len({str(kind).lstrip("/") for kind in _named_dests(pdf)})
    found["other_data"] += _other_data(pdf)
    found["form_fields"] += _has(catalog, "/AcroForm")
    found["page_labels"] += sum(1 for label in _tree_entries(catalog.get("/PageLabels"), "/Nums")
                                if isinstance(label, Dictionary) and str(label.get("/P", "")))
    found["xmp"] += _xmp_left(pdf)
    for key, kind in CATALOG_KEYS.items():
        if kind and _has(catalog, f"/{key}"):
            found[kind] += 1
    found["actions"] += _outside_action(catalog, "/OpenAction")
    found["javascript"] += _get(catalog, "Names/JavaScript") is not None
    found["layers"] += sum(1 for ocg in _ocgs(pdf) if not PLAIN_LAYER.fullmatch(str(ocg.get("/Name", ""))))
    found["tagged_text"] += sum(len(TAGGED_KEYS.findall(stream.read_bytes())) for stream in _content_streams(pdf))
    return {kind: count for kind, count in found.items() if count}


def left_in(data: bytes) -> dict[str, int]:
    """`left`, on a file's bytes."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        return left(pdf)


# ---- the writer: before the pages are read ------------------------------------------------

def _quads(mark) -> list[tuple[float, float, float, float]]:
    """A redaction mark's area in user space: one box per quadrilateral of
    /QuadPoints, else its /Rect."""
    quads = mark.get("/QuadPoints")
    if isinstance(quads, Array) and len(quads) >= 8 and len(quads) % 8 == 0:
        numbers = [float(v) for v in quads]
        out = []
        for index in range(0, len(numbers), 8):
            xs, ys = numbers[index:index + 8:2], numbers[index + 1:index + 8:2]
            out.append((min(xs), min(ys), max(xs), max(ys)))
        return out
    x0, y0, x1, y1 = (float(v) for v in mark.Rect)
    return [(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))]


def _fill(mark) -> bytes:
    """The paint operator for a mark's interior colour, black without one."""
    colour = mark.get("/IC")
    numbers = [float(v) for v in colour] if isinstance(colour, Array) else []
    if len(numbers) == 1:
        return b"%g g" % numbers[0]
    if len(numbers) == 3:
        return b"%g %g %g rg" % tuple(numbers)
    if len(numbers) == 4:
        return b"%g %g %g %g k" % tuple(numbers)
    return b"0 g"


def _touches(rect, boxes) -> bool:
    """Whether an annotation's rectangle overlaps one of the boxes."""
    try:
        x0, y0, x1, y1 = (float(v) for v in rect)
    except (TypeError, ValueError):
        return False
    x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
    return any(x0 < box[2] and box[0] < x1 and y0 < box[3] and box[1] < y1 for box in boxes)


def _remove_annots(page, should_remove) -> None:
    """Remove from the page the annotations for which `should_remove` is true, with their popups."""
    annots = page.get("/Annots")
    if not isinstance(annots, Array):
        return
    items = list(annots)
    removed_indexes = {index for index, annotation in enumerate(items)
                       if isinstance(annotation, Dictionary) and should_remove(annotation)}
    if not removed_indexes:
        return
    # one written inside the list has no object number to know its popup by
    removed_objgens = {items[index].objgen for index in removed_indexes if items[index].is_indirect}

    def popup_of_removed(annotation) -> bool:
        return (isinstance(annotation, Dictionary) and _subtype(annotation) == "/Popup"
                and isinstance(annotation.get("/Parent"), Dictionary)
                and annotation.Parent.objgen in removed_objgens)
    page.Annots = Array([annotation for index, annotation in enumerate(items)
                         if index not in removed_indexes and not popup_of_removed(annotation)])


def lift_marks(data: bytes) -> tuple[bytes, dict[int, list], int]:
    """The redaction marks never applied, taken off the pages for the caller
    to box with its own. `clean_bytes` would apply them by itself, but a page
    it had to make a picture of has another shape afterwards, and boxes meant
    for the page as it was would no longer be in the right place.
    -> (the file, the areas by page from 0, how many marks)."""
    boxes: dict[int, list] = {}
    marks = 0
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for page_index, page in enumerate(pdf.pages):
            found = [annotation for annotation in _annots(page.obj) if _subtype(annotation) == "/Redact"]
            if found:
                marks += len(found)
                boxes[page_index] = [box for mark in found for box in _quads(mark)]
                _remove_annots(page.obj, lambda annotation: _subtype(annotation) == "/Redact")
        if not marks:
            return data, {}, 0
        buffer = io.BytesIO()
        pdf.save(buffer)
    return buffer.getvalue(), boxes, marks


def drop_annotations(data: bytes, boxes: dict[int, list]) -> bytes:
    """Links and other annotations that touch a box go with what is under it:
    a link holds its address, or says where the words were."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        before = after = 0
        for page_index, boxes_on_page in boxes.items():
            page = pdf.pages[page_index].obj
            before += len(_annots(page))
            _remove_annots(page, lambda annotation, boxes_here=boxes_on_page:
                           _touches(annotation.get("/Rect"), boxes_here))
            after += len(_annots(page))
        if before == after:
            return data
        buffer = io.BytesIO()
        pdf.save(buffer)
    return buffer.getvalue()


def _apply_marks(data: bytes) -> tuple[bytes, int]:
    """Redaction marks never applied: what is under each is removed, by the
    redactor, and its area is painted. -> (the file, how many marks)."""
    boxes: dict[int, list] = {}
    fills: dict[int, list] = {}
    marks = 0
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for page_index, page in enumerate(pdf.pages):
            found = [annotation for annotation in _annots(page.obj) if _subtype(annotation) == "/Redact"]
            if not found:
                continue
            marks += len(found)
            for mark in found:
                for box in _quads(mark):
                    boxes.setdefault(page_index, []).append(box)
                    fills.setdefault(page_index, []).append((box, _fill(mark)))
            # links and comments over a mark go with what is under it
            _remove_annots(page.obj, lambda annotation, boxes_here=boxes[page_index]:
                           _subtype(annotation) == "/Redact"
                           or (_subtype(annotation) != "/Popup" and _touches(annotation.get("/Rect"), boxes_here)))
        if not marks:
            return data, 0
        buffer = io.BytesIO()
        pdf.save(buffer)
    out, results = redact_pages(buffer.getvalue(), boxes)
    with pikepdf.open(io.BytesIO(out)) as pdf:
        for page_index, result in results.items():
            if result.flattened:
                continue                  # the picture has its boxes black already
            paint = b"".join(b"q %s %g %g %g %g re f Q\n" % (fill, x0, y0, x1 - x0, y1 - y0)
                             for (x0, y0, x1, y1), fill in fills[page_index])
            page = pdf.pages[page_index]
            page.contents_add(pdf.make_stream(b"q\n"), prepend=True)
            page.contents_add(pdf.make_stream(b"Q\n" + paint))
        buffer = io.BytesIO()
        pdf.save(buffer)
    return buffer.getvalue(), marks


def _drawable(value: str, font) -> bool:
    """Whether qpdf can draw `value` in `font`: WinAnsi when the font says
    so, plain ASCII otherwise (it writes "?" for anything else)."""
    encoding = font.get("/Encoding") if isinstance(font, Dictionary) else None
    try:
        value.encode("cp1252" if encoding == Name.WinAnsiEncoding else "ascii")
    except UnicodeEncodeError:
        return False
    return True


def _field_font(widget, acroform):
    """The font a text field's /DA names, from the form's /DR."""
    default_appearance = None
    node, depth = widget, 0
    while isinstance(node, Dictionary) and default_appearance is None and depth < MAX_DEPTH:
        default_appearance = node.get("/DA")
        node, depth = node.get("/Parent"), depth + 1
    default_appearance = str(default_appearance if default_appearance is not None else acroform.get("/DA", ""))
    match = re.search(r"/([^\s/]+)\s+[\d.]+\s+Tf", default_appearance)
    return _get(acroform, f"DR/Font/{match.group(1)}") if match else None


def _field_value(widget):
    """A field's /V, from its parents when it has none of its own."""
    node, depth = widget, 0
    while isinstance(node, Dictionary) and depth < MAX_DEPTH:
        if "/V" in node:
            return node.V
        node, depth = node.get("/Parent"), depth + 1
    return None


def _draw_annotations(pdf: pikepdf.Pdf) -> int:
    """Comments and form fields drawn into their pages; what cannot be
    drawn is removed. -> how many were removed undrawn (popups aside)."""
    acroform = pdf.Root.get("/AcroForm")
    redraw = isinstance(acroform, Dictionary) and bool(acroform.get("/NeedAppearances", False))
    undrawn = 0
    for page in pdf.pages:
        def wrong(annotation) -> bool:
            if _subtype(annotation) not in ("/Link", "/Popup") and int(annotation.get("/F", 0)) & UNSEEN:
                return True                 # never shown on screen: not drawn now either
            if _subtype(annotation) != "/Widget" or _field_type(annotation) not in ("/Tx", "/Ch"):
                return False
            if not redraw:
                return False                # its own drawing stays, or nothing, below
            value = _field_value(annotation)
            text = str(value) if isinstance(value, pikepdf.String) else ""
            return not _drawable(text, _field_font(annotation, acroform))
        before = len(_annots(page.obj))
        _remove_annots(page.obj, wrong)
        undrawn += before - len(_annots(page.obj))
    if redraw:
        for page in pdf.pages:
            for annotation in _annots(page.obj):
                # qpdf adds its drawing to an old one it does not recognise: the value would be there twice
                if _subtype(annotation) == "/Widget" and _field_type(annotation) in ("/Tx", "/Ch"):
                    _drop(annotation, "/AP")
        pdf.generate_appearance_streams()
    # what shows on screen only: a Hidden, Invisible or NoView one is removed
    # below, never drawn into the page
    pdf.flatten_annotations("screen")
    for page in pdf.pages:
        rest = [annotation for annotation in _annots(page.obj) if _subtype(annotation) != "/Link"]
        undrawn += sum(1 for annotation in rest if _subtype(annotation) != "/Popup")
        _remove_annots(page.obj, lambda annotation: _subtype(annotation) != "/Link")
    return undrawn


def clean_bytes(data: bytes, *, signature_objects: bool = False) -> tuple[bytes, dict]:
    """What a PDF keeps off its pages removed, before the pages are read,
    on a file's bytes. Returns the cleaned file (`data` itself when nothing
    was removed) and the counts, with `removed` (the kinds removed
    outright) and `signature_objects` (counted with the signatures).

    The order of the stages matters: each one counts what it removes while
    the file still says what belongs to what."""
    counts: Counter = Counter()
    removed: set[str] = set()

    # 1. Redaction marks never applied: applied now, by the redactor.
    data, marks = _apply_marks(data)
    if marks:
        counts["redaction_marks"] += marks

    with pikepdf.open(io.BytesIO(data)) as pdf:
        catalog = pdf.Root
        any_to_draw = False       # is there a comment or form field to draw into its page?

        # 2. Annotations, page by page: attachments, replies and code are
        # removed; comments and form fields are counted, to be drawn in 4.
        # Every attached file, the ones only /AF lists too, is counted first,
        # while a file-attachment comment still says which are its own.
        counts["attachments"] += _attached(pdf)
        for page in pdf.pages:
            page_obj = page.obj
            if signature_objects:
                def signature(annotation) -> bool:
                    return _subtype(annotation) in ("/Ink", "/Stamp") or (
                        _subtype(annotation) == "/Widget" and _field_type(annotation) == "/Sig")
                count = sum(1 for annotation in _annots(page_obj) if signature(annotation))
                _remove_annots(page_obj, signature)
                counts["signature_objects"] += count
            attached = sum(1 for annotation in _annots(page_obj) if _subtype(annotation) == "/FileAttachment")
            _remove_annots(page_obj, lambda annotation: _subtype(annotation) == "/FileAttachment")
            counts["attachments"] += attached
            comments = [annotation for annotation in _annots(page_obj) if _subtype(annotation) not in NOT_COMMENTS]
            fields = [annotation for annotation in _annots(page_obj) if _subtype(annotation) == "/Widget"]
            counts["comments"] += len(comments)
            counts["form_fields"] += len(fields)
            any_to_draw = any_to_draw or bool(comments or fields)
            # replies are removed, and what runs code from a comment or a field
            _remove_annots(page_obj, lambda annotation: "/IRT" in annotation)
            for annotation in _annots(page_obj):
                _drop(annotation, "/AA")
                action = annotation.get("/A")
                if isinstance(action, Dictionary) and action.get("/S") == Name.JavaScript:
                    del annotation["/A"]
            if _drop(page_obj, "/Thumb"):
                removed.add("thumbnails")

        # 3. The catalog's lists: attached files, signatures, bookmarks, JavaScript.
        embedded_files = _get(catalog, "Names/EmbeddedFiles")
        counts["attachments"] += len(_tree_entries(embedded_files, "/Names"))
        if embedded_files is not None:
            del catalog.Names["/EmbeddedFiles"]
        if _signatures(pdf):
            removed.add("signature_data")
        counts["bookmarks"] += len(_outline_items(pdf))
        _drop(catalog, "/Outlines")
        if catalog.get("/PageMode") == Name.UseOutlines:
            catalog.PageMode = Name.UseNone
        if _get(catalog, "Names/JavaScript") is not None:
            removed.add("javascript")
            del catalog.Names["/JavaScript"]

        # 4. Comments and form fields are drawn into their pages; the form is removed.
        if any_to_draw:
            undrawn = _draw_annotations(pdf)
            if undrawn:
                counts["not_drawn"] += undrawn
        if _drop(catalog, "/AcroForm"):
            removed.add("form_data")

        # 5. Outside links, and the page and catalog entries removed by name.
        for page in pdf.pages:
            outside = sum(1 for annotation in _annots(page.obj) if _is_outside_link(annotation))
            _remove_annots(page.obj, _is_outside_link)
            counts["links"] += outside
            for key, kind in PAGE_KEYS.items():
                if _drop(page.obj, f"/{key}") and kind:
                    removed.add(kind)
        for key, kind in CATALOG_KEYS.items():
            if _drop(catalog, f"/{key}") and kind:
                removed.add(kind)
        if _outside_action(catalog, "/OpenAction"):
            del catalog["/OpenAction"]
            removed.add("actions")

        # 6. Named destinations become plain ones; then the catalog and the
        # pages keep only what is on the keep-lists.
        named = _resolve_dests(pdf)
        if named:
            counts["named_destinations"] += named
        _keep_only(pdf, removed)

        # 7. Page labels lose their text, and layers their names.
        for label in _tree_entries(catalog.get("/PageLabels"), "/Nums"):
            if isinstance(label, Dictionary) and str(label.get("/P", "")):
                counts["page_labels"] += 1
                del label["/P"]
                if "/S" not in label:
                    label.S = Name.D
        for number, ocg in enumerate(_ocgs(pdf), 1):
            if str(ocg.get("/Name", "")) != f"Layer {number}":
                ocg.Name = pikepdf.String(f"Layer {number}")
                counts["layers"] += 1
            _drop(ocg, "/Usage")
        default = _get(catalog, "OCProperties/D")
        if isinstance(default, Dictionary):
            _drop(default, "/Name")
            _drop(default, "/Creator")

        out = {key: value for key, value in counts.items() if value}
        if removed:
            out["removed"] = sorted(removed)
        if not (changed(out) or out.get("signature_objects") or marks):
            return data, out
        buffer = io.BytesIO()
        pdf.save(buffer, deterministic_id=True)
        return buffer.getvalue(), out


# ---- the writer: once the pages are redacted -------------------------------------------------

def _strip_tagged_text(pdf: pikepdf.Pdf) -> int:
    """Remove the copies of text that tagged content keeps; -> how many."""
    count = 0
    for stream in _content_streams(pdf):
        data = stream.read_bytes()
        if b"BDC" not in data or not TAGGED_KEYS.search(data):
            continue
        stripped, found = TAGGED_TEXT.subn(b"", data)
        if found:
            stream.write(stripped)
            count += found
    for obj in pdf.objects:
        if isinstance(obj, Dictionary):
            for key in ("/ActualText", "/Alt", "/E"):
                if isinstance(obj.get(key), pikepdf.String):
                    del obj[key]
                    count += 1
    return count


def _image_format(pdf: pikepdf.Pdf, obj) -> tuple[object, bytes]:
    """An image's own format (DCTDecode, JPXDecode or None) and its bytes in
    it: other filters may be wrapped round a JPEG."""
    filters = obj.get("/Filter")
    chain = list(filters) if isinstance(filters, Array) else [filters] if filters is not None else []
    if not chain or chain[-1] not in (Name.DCTDecode, Name.DCT, Name.JPXDecode):
        return None, b""
    image_bytes = obj.read_raw_bytes()
    if len(chain) > 1:
        outer = pdf.make_stream(image_bytes)
        outer["/Filter"] = Array(chain[:-1])
        parms = obj.get("/DecodeParms")
        if isinstance(parms, Array):
            outer["/DecodeParms"] = Array(list(parms)[:-1])
        image_bytes = outer.read_bytes()
    return Name.JPXDecode if chain[-1] == Name.JPXDecode else Name.DCTDecode, image_bytes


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


def _strip_inline_images(pdf: pikepdf.Pdf, image_counts: dict) -> None:
    """The same for JPEGs written into the drawing instructions themselves.
    Only the image's own bytes change, filled up with zeros to the length
    they had, since the instructions may state it."""
    for stream in _drawing_streams(pdf):
        data = stream.read_bytes()
        if b"DCT" not in data:
            continue
        stripped = data
        for instruction in pikepdf.parse_content_stream(stream):
            if not isinstance(instruction, pikepdf.ContentStreamInlineImage):
                continue
            inline_image = instruction.iimage
            chain = [str(f) for f in inline_image.filters]
            if not chain or chain[-1] not in ("/DCT", "/DCTDecode"):
                continue
            image_counts["images"] += 1
            raw = inline_image._data._inline_image_raw_bytes()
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
                if raw not in stripped:
                    raise ValueError("picture not found in its instructions")
            except (ValueError, KeyError, pikepdf.PdfError):
                image_counts["unreadable"] += 1
                continue
            stripped = stripped.replace(raw, clean)
            image_counts["stripped"] += 1
            image_counts["gps"] += found.gps
        if stripped != data:
            stream.write(stripped)


def _strip_images(pdf: pikepdf.Pdf) -> dict:
    """Metadata removed from every image in a PDF (`image_meta`): each
    image's XMP stream, a JPEG's own metadata segments and a JPEG 2000's
    boxes and comments, losslessly. One that can't be read well enough for
    that is counted `unreadable`: its metadata, if any, is still there."""
    image_counts = {"images": 0, "stripped": 0, "gps": 0, "unreadable": 0}
    for obj in list(pdf.objects):
        if not isinstance(obj, Stream) or obj.get("/Subtype") != Name.Image:
            continue
        image_counts["images"] += 1
        changed = _drop(obj, "/Metadata")
        try:
            image_format, raw = _image_format(pdf, obj)
            clean, found = ((raw, None) if image_format is None else
                            strip_jp2(raw) if image_format == Name.JPXDecode else strip_jpeg_or_repair(raw))
        except (ValueError, pikepdf.PdfError):
            image_counts["unreadable"] += 1
            image_format, raw, clean, found = None, b"", b"", None
        if clean != raw:
            parms = obj.get("/DecodeParms")
            last = parms[-1] if isinstance(parms, Array) and len(parms) else parms
            obj.write(clean, filter=image_format, decode_parms=last if isinstance(last, Dictionary) else None)
            changed = True
            if found is not None and found.gps:
                image_counts["gps"] += 1
        image_counts["stripped"] += changed
    _strip_inline_images(pdf, image_counts)
    return image_counts


def _clear_xmp(pdf: pikepdf.Pdf) -> None:
    """Every XMP stream unreferenced, so the save leaves it out."""
    for obj in [pdf.Root, *pdf.objects]:
        if isinstance(obj, (Dictionary, Stream)) and "/Metadata" in obj:
            meta = obj.get("/Metadata")
            if obj is pdf.Root or (isinstance(meta, Stream) and meta.get("/Type") == Name.Metadata):
                del obj["/Metadata"]


def finish_bytes(data: bytes) -> tuple[bytes, dict, dict]:
    """Once the pages are redacted: image metadata removed, the tagged-text
    copies removed, the XMP, the document properties and the file's ID removed. The
    ID is made anew from the content: the original's would link the two files.
    -> (the file, the counts, the image counts)."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        image_counts = _strip_images(pdf)
        out: dict = {}
        tagged = _strip_tagged_text(pdf)
        if tagged:
            out["tagged_text"] = tagged
        _clear_xmp(pdf)
        if "/Info" in pdf.trailer:
            del pdf.trailer["/Info"]
        if "/ID" in pdf.trailer:
            del pdf.trailer["/ID"]
        buffer = io.BytesIO()
        pdf.save(buffer, deterministic_id=True)
        return buffer.getvalue(), out, image_counts
