"""Hidden data in a PDF's pictures: strip it losslessly, and say what was there.

A photo carries more than its pixels:
- EXIF: the GPS position where it was taken (often a home), the date and
  time, the camera's serial number, sometimes the owner's name, and a small
  thumbnail of the original that survives edits to the visible picture;
- XMP and IPTC: names, captions, places;
- comments, and in a JPEG, extra pictures appended after the main one (a
  phone's depth map, a second exposure).

`strip_jpeg` copies a file keeping only what decoding needs. Nothing is
re-encoded, so the pixels are exactly the same. Kept on purpose: the JFIF
header (without its thumbnail), the ICC colour profile (APP2) and Adobe's
colour transform (APP14). Every other APPn, COM and anything after the end
of the picture are dropped. `strip_jp2` keeps the boxes that say how to
decode a JPEG 2000; XML and UUID boxes go, and comments are blanked.
"""
from __future__ import annotations

import io
import struct
from dataclasses import dataclass, field

from PIL import Image

JPEG_SOI = b"\xff\xd8"

# APPn segments kept, by marker and the identifier their payload starts with
_JPEG_KEEP_APP = {0xE0: (b"JFIF\x00",), 0xE2: (b"ICC_PROFILE\x00",), 0xEE: (b"Adobe",)}
# markers with no length field
_JPEG_STANDALONE = {0x01, *range(0xD0, 0xD8)}

# EXIF tags worth naming in the report (never their values)
_GPS_IFD = 0x8825
_EXIF_IFD = 0x8769
_SERIAL_TAGS = {0xA431, 0xA435}                  # BodySerialNumber, LensSerialNumber
_OWNER_TAGS = {0xA430, 0x013B, 0x8298}           # CameraOwnerName, Artist, Copyright
_DATE_TAGS = {0x0132, 0x9003, 0x9004}            # DateTime, DateTimeOriginal, DateTimeDigitized


@dataclass
class Found:
    """What a picture carried besides its pixels (kinds only, no values)."""
    kinds: set[str] = field(default_factory=set)

    @property
    def gps(self) -> bool:
        return "gps" in self.kinds


def _exif_kinds(tiff: bytes) -> set[str]:
    """Kinds found in an EXIF block (TIFF bytes, with or without "Exif\\0\\0")."""
    kinds = {"exif"}
    try:
        exif = Image.Exif()
        exif.load(tiff)
        ifd0 = dict(exif)
        sub = dict(exif.get_ifd(_EXIF_IFD))
        gps = dict(exif.get_ifd(_GPS_IFD))
    except Exception:  # an unreadable block is still dropped; just not described
        return kinds
    tags = set(ifd0) | set(sub)
    if gps:
        kinds.add("gps")
    if tags & _SERIAL_TAGS:
        kinds.add("serial")
    if tags & _OWNER_TAGS:
        kinds.add("owner")
    if tags & _DATE_TAGS:
        kinds.add("date")
    if JPEG_SOI + b"\xff" in tiff[8:]:
        kinds.add("thumbnail")
    return kinds


def _xmp_kinds(xmp: bytes) -> set[str]:
    kinds = {"xmp"}
    if b"GPSLatitude" in xmp or b"GPSLongitude" in xmp:
        kinds.add("gps")
    if b"SerialNumber" in xmp:
        kinds.add("serial")
    return kinds


def strip_jpeg(data: bytes) -> tuple[bytes, Found]:
    """A JPEG with its metadata segments dropped, losslessly; and what they held.

    Raises ValueError for data that isn't a well-formed JPEG (the caller
    re-encodes it from its pixels instead).
    """
    if not data.startswith(JPEG_SOI):
        raise ValueError("not a JPEG")
    found = Found()
    out = bytearray(JPEG_SOI)
    i, n = 2, len(data)
    in_scan = False
    while i < n:
        if in_scan:
            # entropy-coded data runs to the next marker that isn't a stuffed
            # byte (FF00) or a restart marker (FFD0-FFD7)
            j = i
            while True:
                j = data.find(b"\xff", j)
                if j < 0 or j + 1 >= n:
                    raise ValueError("JPEG ends inside its picture data")
                nxt = data[j + 1]
                if nxt == 0x00 or 0xD0 <= nxt <= 0xD7 or nxt == 0xFF:
                    j += 1 if nxt == 0xFF else 2
                    continue
                break
            out += data[i:j]
            i = j
            in_scan = False
        if data[i] != 0xFF:
            raise ValueError("JPEG marker expected")
        while i < n and data[i] == 0xFF:          # fill bytes
            i += 1
        if i >= n:
            raise ValueError("JPEG ends inside a marker")
        marker = data[i]
        i += 1
        if marker == 0xD9:                        # end of the picture: drop what follows
            out += b"\xff\xd9"
            if i < n and data[i:].strip(b"\x00"):
                found.kinds.add("trailing")
            return bytes(out), found
        if marker in _JPEG_STANDALONE:
            out += bytes((0xFF, marker))
            continue
        if i + 2 > n:
            raise ValueError("JPEG segment length missing")
        (length,) = struct.unpack(">H", data[i:i + 2])
        if length < 2 or i + length > n:
            raise ValueError("JPEG segment runs past the end")
        payload = data[i + 2:i + length]
        segment = bytes((0xFF, marker)) + data[i:i + length]
        i += length
        if 0xE0 <= marker <= 0xEF or marker == 0xFE:
            keep = any(payload.startswith(p) for p in _JPEG_KEEP_APP.get(marker, ()))
            if keep and marker == 0xE0 and len(payload) > 14:
                # a JFIF header with a thumbnail: keep the header, thumbnail 0x0
                segment = b"\xff\xe0" + struct.pack(">H", 16) + payload[:12] + b"\x00\x00"
                found.kinds.add("thumbnail")
            if keep:
                out += segment
                continue
            if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
                found.kinds |= _exif_kinds(payload)
            elif marker == 0xE1 and b"ns.adobe.com/xap" in payload[:64]:
                found.kinds |= _xmp_kinds(payload)
            elif marker == 0xED:
                found.kinds.add("iptc")
            elif marker == 0xFE:
                found.kinds.add("comment")
            else:
                found.kinds.add("other")
            continue
        out += segment
        if marker == 0xDA:                        # start of scan: picture data follows
            in_scan = True
    raise ValueError("JPEG has no end marker")


_JP2_SIGNATURE = b"\x00\x00\x00\x0cjP  \r\n\x87\n"
_J2K_START = b"\xff\x4f\xff\x51"               # a bare codestream: SOC, SIZ
# the boxes that say how to decode the picture; XML, UUID and the rest go
_JP2_KEEP = {b"jP  ", b"ftyp", b"rreq", b"jp2h", b"jpch", b"jplh", b"jp2c"}


def _blank_j2k_comments(code: bytes, found: Found) -> bytes:
    """A JPEG 2000 codestream with its comments' text blanked in place: the
    lengths inside it stay true, so nothing else has to change."""
    out = bytearray(code)
    i, n = 2, len(code)
    part = None                                   # where this tile part ends (0: at the end)
    while i + 2 <= n:
        marker = code[i:i + 2]
        if marker == b"\xff\xd9":                 # end of the picture
            return bytes(out[:i + 2])
        if marker == b"\xff\x93":                 # data follows, to the end of its tile part
            if part is None:
                raise ValueError("JPEG 2000 data outside a tile part")
            i = part or (n - 2 if code.endswith(b"\xff\xd9") else n)
            continue
        if i + 4 > n or marker[0] != 0xFF:
            raise ValueError("JPEG 2000 marker expected")
        (length,) = struct.unpack(">H", code[i + 2:i + 4])
        end = i + 2 + length
        if length < 2 or end > n:
            raise ValueError("JPEG 2000 segment runs past the end")
        if marker == b"\xff\x90":                 # a tile part: its length is from here
            if length != 10:
                raise ValueError("JPEG 2000 tile part header")
            (size,) = struct.unpack(">I", code[i + 6:i + 10])
            if size and (size < 14 or i + size > n):
                raise ValueError("JPEG 2000 tile part runs past the end")
            part = i + size if size else 0
        elif marker == b"\xff\x64":
            if code[i + 6:end].strip():
                found.kinds.add("comment")
            out[i + 6:end] = b" " * max(0, end - i - 6)
        i = end
    if i < n:
        raise ValueError("JPEG 2000 ends inside a marker")
    return bytes(out)


def strip_jp2(data: bytes) -> tuple[bytes, Found]:
    """A JPEG 2000 (a JP2 file or a bare codestream) with its metadata boxes
    dropped and its comments blanked, losslessly; and what they held.
    ValueError for data that isn't well formed."""
    found = Found()
    if data.startswith(_J2K_START):
        return _blank_j2k_comments(data, found), found
    if not data.startswith(_JP2_SIGNATURE):
        raise ValueError("not a JPEG 2000")
    out = bytearray()
    i, n, pictures = 0, len(data), 0
    while i < n:
        if i + 8 > n:
            raise ValueError("JPEG 2000 ends inside a box")
        (size,) = struct.unpack(">I", data[i:i + 4])
        kind, head = data[i + 4:i + 8], 8
        if size == 1:
            if i + 16 > n:
                raise ValueError("JPEG 2000 ends inside a box")
            (size,) = struct.unpack(">Q", data[i + 8:i + 16])
            head = 16
        elif size == 0:
            size = n - i
        if size < head or i + size > n:
            raise ValueError("JPEG 2000 box runs past the end")
        body = data[i + head:i + size]
        i += size
        if kind == b"jp2c":
            pictures += 1
            body = _blank_j2k_comments(body, found)
        if kind in _JP2_KEEP:
            out += struct.pack(">I4s", 8 + len(body), kind) + body
        elif kind == b"xml ":
            found.kinds |= _xmp_kinds(body)
        else:
            found.kinds.add("other")
    if not pictures:
        raise ValueError("JPEG 2000 without a picture")
    return bytes(out), found


def strip_jpeg_or_repair(data: bytes) -> tuple[bytes, Found]:
    """`strip_jpeg`, for a JPEG that may be damaged. One cut short (no end
    marker) gets its end back and keeps its picture data as it is; any other
    is made again from its pixels. ValueError if neither can be done."""
    for tail in (b"", b"\xff\xd9"):
        try:
            return strip_jpeg(data + tail)
        except ValueError:
            continue
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.format != "JPEG" or im.mode not in ("L", "RGB", "CMYK"):
                raise ValueError("not a JPEG that can be made again")
            icc = im.info.get("icc_profile")
            im.load()
            buf = io.BytesIO()
            Image.frombytes(im.mode, im.size, im.tobytes()).save(buf, "JPEG", quality=95, subsampling=0, icc_profile=icc)
    except Exception as e:
        raise ValueError("a JPEG that can't be read") from e
    return strip_jpeg(buf.getvalue())[0], Found({"other"})
