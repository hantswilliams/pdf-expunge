# Adapted from EmbedPDF's CloudPDF Runtime Additions, core/fpdfapi/edit/cpdf_image_redactor.cpp
# Copyright 2025-2026 CloudPDF LTD, SPDX-License-Identifier: Apache-2.0
# Changed: rewritten in Python on pikepdf, pdfminer.six and PDFium.
# See NOTICE and THIRD_PARTY_LICENSES.
"""Erase what is under boxes from an image a PDF page draws.

`erase()` reads one image as it is placed on the page and returns a new
image object with the samples under the boxes blanked, for that one place:
the original, which another page may draw, is never written to. The method
is EmbedPDF's:

  - the samples are kept as the file has them where they can be read: the
    same colour space, bit depth and /Decode, so grey stays grey and one
    bit stays one bit, and nothing outside the boxes changes by a single
    sample. A JPEG's samples are read once and written without loss;
  - an image whose samples cannot be read that way (JBIG2, CCITT, JPEG
    2000, a CMYK JPEG) is read as PDFium shows it and written as grey, RGB
    or one bit;
  - its soft mask and its mask are blanked over the same area, because a
    shape can be carried in the mask alone;
  - an image the boxes cover whole, or that cannot be read at all, is not
    rewritten: the caller takes it out of the page. It is never kept under
    a cover.

A hole is the colour of paper (white, or no ink) and opaque. Everything is
written with Flate.
"""
from __future__ import annotations

import io
import zlib
from dataclasses import dataclass

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from pikepdf import Array, Dictionary, Name
from PIL import Image
from pypdfium2 import raw

from .content import Matrix

Box = tuple[float, float, float, float]      # x0, y0, x1, y1 in PDF user space
Grid = tuple[int, int, int, int]             # columns x0..x1, rows y0..y1 from the top; the ends are one past

GENERAL = {"/FlateDecode", "/Fl", "/LZWDecode", "/LZW", "/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx",
           "/RunLengthDecode", "/RL"}
JPEG = {"/DCTDecode", "/DCT"}
# What a new image keeps of the old: how, where and when it is drawn.
# Metadata, alternates and OPI are other copies of the pixels; /Filter and
# /DecodeParms belong to the old bytes.
IMAGE_KEYS = ("/ColorSpace", "/BitsPerComponent", "/Decode", "/ImageMask", "/Intent", "/Interpolate", "/OC",
              "/StructParent")
SOFT_MASK_KEYS = ("/ColorSpace", "/BitsPerComponent", "/Decode", "/Matte", "/Interpolate")
MASK_KEYS = ("/ImageMask", "/BitsPerComponent", "/Decode", "/Interpolate")
SHOWN_KEYS = ("/Intent", "/Interpolate", "/OC", "/StructParent")      # of an image written as PDFium shows it

# what a blanked sample is
PAPER, UNPAINTED, PAINTED, OPAQUE = "paper", "unpainted", "painted", "opaque"


@dataclass
class Erased:
    """What `erase` found for one placed image."""
    new: pikepdf.Object | None = None    # the image to draw in its place
    whole: bool = False                  # take the image out of the page
    why: str | None = None               # why whole, when it was not simply covered


def grid_boxes(ctm: Matrix, width: int, height: int, boxes: list[Box]) -> list[Grid]:
    """The samples of a `width` x `height` image, drawn in the unit square
    through `ctm`, that the boxes touch: whole samples, and on an image that
    is turned, the upright box around each box, which errs towards erasing."""
    a, b, c, d, e, f = ctm
    det = a * d - b * c
    if abs(det) < 1e-12 or width <= 0 or height <= 0:
        return []
    out = []
    for x0, y0, x1, y1 in boxes:
        us, vs = [], []
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            us.append((d * (x - e) - c * (y - f)) / det)
            vs.append((a * (y - f) - b * (x - e)) / det)
        if max(us) <= 0 or min(us) >= 1 or max(vs) <= 0 or min(vs) >= 1:
            continue
        gx0, gx1 = max(0, int(np.floor(min(us) * width))), min(width, int(np.ceil(max(us) * width)))
        gy0, gy1 = max(0, int(np.floor((1 - max(vs)) * height))), min(height, int(np.ceil((1 - min(vs)) * height)))
        if gx1 > gx0 and gy1 > gy0:
            out.append((gx0, gy0, gx1, gy1))
    return out


def covers_all(width: int, height: int, grid: list[Grid]) -> bool:
    if any(g == (0, 0, width, height) for g in grid):
        return True
    xs = sorted({0, width, *(g[0] for g in grid), *(g[2] for g in grid)})
    ys = sorted({0, height, *(g[1] for g in grid), *(g[3] for g in grid)})
    cells = np.zeros((len(ys) - 1, len(xs) - 1), dtype=bool)
    for x0, y0, x1, y1 in grid:
        cells[ys.index(y0):ys.index(y1), xs.index(x0):xs.index(x1)] = True
    return bool(cells.all())


def _names(value) -> list[str]:
    if value is None:
        return []
    return [str(v) for v in value] if isinstance(value, Array) else [str(value)]


def _color_space(image, resources):
    cs = image.get("/ColorSpace")
    if isinstance(cs, Name) and not str(cs).startswith(("/Device", "/Cal", "/Pattern")):
        try:
            return resources["/ColorSpace"][cs]      # a named one (inline images; some writers)
        except Exception:
            return cs
    return cs


def components(cs) -> int | None:
    """How many numbers one sample of this colour space has."""
    try:
        if cs is None:
            return None
        if isinstance(cs, Name):
            return {"/DeviceGray": 1, "/CalGray": 1, "/G": 1, "/DeviceRGB": 3, "/CalRGB": 3, "/RGB": 3,
                    "/DeviceCMYK": 4, "/CMYK": 4}.get(str(cs))
        kind = str(cs[0])
        if len(cs) == 1:
            return components(cs[0])
        if kind == "/ICCBased":
            return int(cs[1]["/N"])
        if kind == "/DeviceN":
            return len(cs[1])
        return {"/CalGray": 1, "/CalRGB": 3, "/Lab": 3, "/Indexed": 1, "/I": 1, "/Separation": 1}.get(kind)
    except Exception:
        return None


def _lightest_index(cs, top: int) -> int:
    """The palette entry of an Indexed colour space nearest to paper."""
    try:
        n = components(cs[1])
        table = cs[3]
        table = table.read_bytes() if isinstance(table, pikepdf.Stream) else bytes(table)
        if n not in (1, 3, 4):
            return 0
        entries = [table[i * n:(i + 1) * n] for i in range(min(top, int(cs[2])) + 1)]
        light = [(-sum(e) if n == 4 else sum(e)) if len(e) == n else float("-inf") for e in entries]
        return max(range(len(light)), key=light.__getitem__)
    except Exception:
        return 0


def hole_samples(kind: str, image, cs, n: int, bpc: int) -> list[int] | None:
    """The sample, per component, that a blanked place holds."""
    top = (1 << bpc) - 1
    decode = image.get("/Decode")
    decode = [float(v) for v in decode] if decode is not None else None
    if kind in (PAINTED, UNPAINTED):
        inverted = bool(decode and decode[0])      # a stencil paints where its sample decodes to 0
        return [0 if (kind == PAINTED) != inverted else 1]
    family = str(cs[0]) if isinstance(cs, Array) else str(cs)
    if isinstance(cs, Array) and len(cs) == 1:
        family = str(cs[0])
    ranges = [(0.0, 1.0)] * n
    if kind == OPAQUE:
        values = [1.0] * n
    elif family in ("/Indexed", "/I"):
        values, ranges = [float(_lightest_index(cs, top))], [(0.0, float(top))]
    elif family == "/Lab":
        r = [float(v) for v in cs[1].get("/Range", [-100, 100, -100, 100])]
        values, ranges = [100.0, 0.0, 0.0], [(0.0, 100.0), (r[0], r[1]), (r[2], r[3])]
    elif family in ("/DeviceCMYK", "/CMYK", "/Separation", "/DeviceN") or (family == "/ICCBased" and n == 4):
        values = [0.0] * n
    elif family in ("/DeviceGray", "/G", "/CalGray", "/DeviceRGB", "/RGB", "/CalRGB", "/ICCBased"):
        values = [1.0] * n
    else:
        return None
    if decode is not None and len(decode) >= 2 * n:
        ranges = [(decode[2 * i], decode[2 * i + 1]) for i in range(n)]
    out = []
    for v, (lo, hi) in zip(values, ranges):
        out.append(0 if hi == lo else int(min(top, max(0, round((v - lo) / (hi - lo) * top)))))
    return out


def _read_samples(pdf: pikepdf.Pdf, image, n: int, bpc: int, width: int, height: int) -> bytearray | None:
    """The image's samples as its colour space reads them, rows from the
    top, each row filled up to a whole byte; None when its filters do not
    leave them."""
    filters = _names(image.get("/Filter"))
    pitch = (width * n * bpc + 7) // 8
    try:
        if all(f in GENERAL for f in filters):
            data = image.read_bytes()
        elif filters[-1] in JPEG and all(f in GENERAL for f in filters[:-1]) and bpc == 8 and n in (1, 3):
            parms = image.get("/DecodeParms")
            parms = list(parms) if isinstance(parms, Array) else [parms]
            last = parms[-1] if len(parms) == len(filters) else None
            if isinstance(last, Dictionary) and n == 3 and not int(last.get("/ColorTransform", 1)):
                return None                  # stored as RGB by an entry only the PDF holds
            jpeg = image.read_raw_bytes()
            if len(filters) > 1:
                outer = pdf.make_stream(jpeg)
                outer["/Filter"] = Array([Name(f) for f in filters[:-1]])
                if len(parms) == len(filters) and any(p is not None for p in parms[:-1]):
                    outer["/DecodeParms"] = Array(parms[:-1])
                jpeg = outer.read_bytes()
            with Image.open(io.BytesIO(jpeg)) as im:
                if im.size != (width, height) or im.mode != ("L" if n == 1 else "RGB"):
                    return None
                data = im.tobytes()
        else:
            return None
    except Exception:
        return None
    data = bytearray(data[:pitch * height])
    data.extend(bytes(pitch * height - len(data)))        # short data reads as zeros
    return data


def _fill(data: bytearray, width: int, height: int, n: int, bpc: int, grid: list[Grid], hole: list[int]) -> None:
    pitch = (width * n * bpc + 7) // 8
    rows = np.frombuffer(data, dtype=np.uint8).reshape(height, pitch)
    if bpc == 8:
        px = rows[:, :width * n].reshape(height, width, n)
        for x0, y0, x1, y1 in grid:
            px[y0:y1, x0:x1] = hole
    elif bpc == 16:
        px = rows[:, :width * n * 2].reshape(height, width, n, 2)
        for x0, y0, x1, y1 in grid:
            px[y0:y1, x0:x1] = [[v >> 8, v & 0xFF] for v in hole]
    else:
        one = np.array([(v >> (bpc - 1 - k)) & 1 for v in hole for k in range(bpc)], dtype=np.uint8)
        for x0, y0, x1, y1 in grid:
            bits = np.unpackbits(rows[y0:y1], axis=1)
            bits[:, x0 * n * bpc:x1 * n * bpc] = np.tile(one, x1 - x0)
            rows[y0:y1] = np.packbits(bits, axis=1)


def _stream(pdf: pikepdf.Pdf, data: bytes, width: int, height: int, source, keys) -> pikepdf.Object:
    new = pdf.make_stream(zlib.compress(bytes(data)))
    new["/Type"], new["/Subtype"] = Name.XObject, Name.Image
    new["/Width"], new["/Height"] = width, height
    new["/Filter"] = Name.FlateDecode
    for key in keys:
        if source.get(key) is not None:
            new[key] = source[key]
    return new


def _shown(pdf: pikepdf.Pdf, image) -> np.ndarray | None:
    """The image as PDFium shows it, masks aside: height x width x (1 or 3),
    8 bits. A stencil comes back with 255 where it paints."""
    try:
        alone = pdf.make_stream(image.read_raw_bytes())
        for key in image.keys():
            if key not in ("/Length", "/SMask", "/Mask", "/Metadata", "/Alternates", "/OPI"):
                alone[key] = image[key]
        tmp = pikepdf.new()
        tmp.add_blank_page(page_size=(72, 72))
        tmp.pages[0].obj["/Resources"] = Dictionary(XObject=Dictionary(Im0=tmp.copy_foreign(alone)))
        tmp.pages[0].obj["/Contents"] = tmp.make_stream(b"q 72 0 0 72 0 0 cm /Im0 Do Q")
        buf = io.BytesIO()
        tmp.save(buf)
        doc = pdfium.PdfDocument(buf.getvalue())
        try:
            page = doc[0]
            objs = list(page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE]))
            if len(objs) != 1:
                return None
            bitmap = objs[0].get_bitmap(render=False)
            px = np.array(bitmap.to_numpy())
            if px.ndim == 2:
                px = px[:, :, None]
            px = px[:, :, :1] if px.shape[2] == 1 else px[:, :, 2::-1]       # BGR(x) to RGB
            if px.shape[2] == 3 and (px[:, :, 0] == px[:, :, 1]).all() and (px[:, :, 1] == px[:, :, 2]).all():
                px = px[:, :, :1]                                            # grey stays grey
            return np.ascontiguousarray(px)
        finally:
            doc.close()
    except Exception:
        return None


def _blanked(pdf: pikepdf.Pdf, image, ctm: Matrix, boxes: list[Box], kind: str, resources, keys):
    """A new stream for `image` (an image, its soft mask or its mask) with
    what is under the boxes blanked, and whether it keeps the old one's
    samples; (None, False) when it cannot be made."""
    try:
        width, height = int(image["/Width"]), int(image["/Height"])
    except Exception:
        return None, False
    grid = grid_boxes(ctm, width, height, boxes)
    stencil = kind in (PAINTED, UNPAINTED)
    cs = None if stencil else _color_space(image, resources)
    n = 1 if stencil else components(cs)
    bpc = 1 if stencil else int(image.get("/BitsPerComponent", 0))
    if n and bpc in (1, 2, 4, 8, 16):
        hole = hole_samples(kind, image, cs, n, bpc)
        data = _read_samples(pdf, image, n, bpc, width, height) if hole is not None else None
        if data is not None:
            _fill(data, width, height, n, bpc, grid, hole)
            return _stream(pdf, data, width, height, image, keys), True
    # as PDFium shows it: colour space and /Decode are already applied
    if kind == PAPER and (isinstance(image.get("/Mask"), Array) or int(image.get("/SMaskInData", 0))):
        return None, False       # transparency that the shown picture does not carry
    px = _shown(pdf, image)
    if px is None or px.shape[:2] != (height, width):
        return None, False
    for x0, y0, x1, y1 in grid:
        px[y0:y1, x0:x1] = 0 if kind == UNPAINTED else 255       # white, opaque, painted
    return _write_shown(pdf, px, image, kind, bpc, keys), False


def _write_shown(pdf: pikepdf.Pdf, px: np.ndarray, image, kind: str, bpc: int, keys) -> pikepdf.Object:
    height, width, n = px.shape
    stencil = kind in (PAINTED, UNPAINTED)
    two_level = n == 1 and (stencil or bpc == 1) and bool(np.isin(px, (0, 255)).all())
    if stencil and not two_level:
        px, two_level = np.where(px > 127, 255, 0).astype(np.uint8), True
    kept = [k for k in keys if k in SHOWN_KEYS] if kind == PAPER else [k for k in keys if k == "/Interpolate"]
    if two_level:
        # a stencil paints where its sample is 0; grey is white where it is 1
        bits = (px[:, :, 0] == 0) if stencil else (px[:, :, 0] == 255)
        new = _stream(pdf, np.packbits(bits, axis=1).tobytes(), width, height, image, kept)
        new["/BitsPerComponent"] = 1
    else:
        new = _stream(pdf, px.tobytes(), width, height, image, kept)
        new["/BitsPerComponent"] = 8
    if stencil:
        new["/ImageMask"] = True
    else:
        new["/ColorSpace"] = Name.DeviceGray if n == 1 else Name.DeviceRGB
    return new


def erase(pdf: pikepdf.Pdf, image, ctm: Matrix, boxes: list[Box], resources=None) -> Erased | None:
    """Blank what `boxes` (PDF user space) cover of `image`, drawn in the unit
    square through `ctm`. None when no box touches it. The new image is an
    object of `pdf` that nothing refers to yet."""
    try:
        width, height = int(image["/Width"]), int(image["/Height"])
    except Exception:
        return Erased(whole=True, why="image without a size") if touches(ctm, boxes) else None
    grid = grid_boxes(ctm, width, height, boxes)
    if not grid:
        return None
    if covers_all(width, height, grid):
        return Erased(whole=True)
    stencil = bool(image.get("/ImageMask", False))
    soft, mask = image.get("/SMask"), image.get("/Mask")
    if isinstance(soft, pikepdf.Stream):
        mask = None
    new, kept = _blanked(pdf, image, ctm, boxes, UNPAINTED if stencil else PAPER, resources, IMAGE_KEYS)
    if new is None:
        return Erased(whole=True, why="image that cannot be read")
    if isinstance(soft, pikepdf.Stream):
        matte = soft.get("/Matte")       # a colour of the image's colour space, blended into its samples
        if matte is not None and not kept:
            return Erased(whole=True, why="image blended with a colour of a colour space it no longer has")
        new_soft, _ = _blanked(pdf, soft, ctm, boxes, OPAQUE, resources, SOFT_MASK_KEYS)
        if new_soft is None:
            return Erased(whole=True, why="soft mask that cannot be read")
        if matte is not None:
            new_soft["/Matte"] = matte
        new["/SMask"] = new_soft
    elif isinstance(mask, pikepdf.Stream):
        new_mask, _ = _blanked(pdf, mask, ctm, boxes, PAINTED, resources, MASK_KEYS)
        if new_mask is None:
            return Erased(whole=True, why="mask that cannot be read")
        new["/Mask"] = new_mask
    elif isinstance(mask, Array):
        new["/Mask"] = mask          # colour-key ranges are sample values, which the samples keep
    return Erased(new=new)


def touches(ctm: Matrix, boxes: list[Box]) -> bool:
    """Does any box touch the unit square drawn through `ctm`."""
    return bool(grid_boxes(ctm, 1000, 1000, boxes))
