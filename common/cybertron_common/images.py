"""Raster image identification without an imaging library (SPEC 4.7 "Pictures").

Used by the control server (chat attachments) and by programd (the ``image_view`` tool), so both
judge a picture the same way: by its first bytes, never by a file name or a claimed type.

    sniff(data)       -> "image/png" | "image/jpeg" | "image/gif" | "image/webp" | ""
    dimensions(data)  -> (width, height) | None      parsed from the header
    damage(data)      -> "" | why the file is not a whole picture (container checks, no decoding)
    inspect(data)     -> ImageInfo                   raises ImageError with a readable reason

Every function costs a bounded number of Python steps whatever the file holds (they run on the
control server's event loop): the JPEG segment walk and the PNG chunk walk are capped, the rest
is fixed-offset reads and C-speed scans.

Only these four formats are accepted anywhere pictures go to a model: they are what both wire
protocols take. SVG is text that can carry script and is refused like every other format.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass

MAX_IMAGE_BYTES = 10 * 1024 * 1024          # one picture, as uploaded / as read from disk
ACCEPTED = "PNG, JPEG, GIF or WebP"

MAX_JPEG_STEPS = 2048                       # markers / fill bytes walked before the picture data
MAX_PNG_CHUNKS = 65536                      # 10 MiB in the usual 8 KiB chunks is 1280

EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
LABELS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/gif": "GIF", "image/webp": "WebP"}

# JPEG start-of-frame markers (the segment that carries the size). 0xC4 (DHT), 0xC8 (JPG) and
# 0xCC (DAC) share the range but are not frames.
_SOF = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}


class ImageError(ValueError):
    """Not an acceptable picture; the message can be shown to a user or a model."""


@dataclass(frozen=True)
class ImageInfo:
    mime: str
    width: int
    height: int
    size: int

    @property
    def ext(self) -> str:
        return EXTENSIONS[self.mime]

    @property
    def label(self) -> str:
        return LABELS[self.mime]


def sniff(data: bytes) -> str:
    """Mime type judged by the magic bytes; '' for anything that is not one of the four."""
    head = bytes(data[:16])
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _png(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[12:16] != b"IHDR":
        return None
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _gif(data: bytes) -> tuple[int, int] | None:
    if len(data) < 10:
        return None
    return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")


def _jpeg_walk(data: bytes) -> tuple[tuple[int, int] | None, int]:
    """``((width, height) | None, offset of the first start-of-scan after the frame header or
    -1)``. The walk over the segments before the picture data is bounded by MAX_JPEG_STEPS, so
    its cost does not grow with the file: real files have a few dozen segments there, and a
    file made of millions of tiny ones (or of fill bytes) is refused instead of being walked."""
    i, n = 2, len(data)
    size: tuple[int, int] | None = None
    for _ in range(MAX_JPEG_STEPS):
        if i + 4 > n or data[i] != 0xFF:
            break
        marker = data[i + 1]
        if marker == 0xFF:                  # fill byte before a marker
            i += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:    # markers without a length
            i += 2
            continue
        if marker == 0xD9:                  # end of image before any picture data
            break
        if marker == 0xDA:                  # start of scan: the picture data begins
            return size, (i if size is not None else -1)
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if length < 2:
            break
        if marker in _SOF and size is None:
            if i + 9 > n:
                break
            size = int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + length
    return size, -1


def _jpeg(data: bytes) -> tuple[int, int] | None:
    return _jpeg_walk(data)[0]


def _webp(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30:
        return None
    kind = data[12:16]
    if kind == b"VP8 ":                     # lossy: frame tag (3 bytes), start code, 14-bit sizes
        if data[23:26] != b"\x9d\x01\x2a":
            return None
        return (int.from_bytes(data[26:28], "little") & 0x3FFF,
                int.from_bytes(data[28:30], "little") & 0x3FFF)
    if kind == b"VP8L":                     # lossless: signature byte, then 14+14 bits, minus one
        if data[20] != 0x2F:
            return None
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if kind == b"VP8X":                     # extended: 24-bit canvas size, minus one
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    return None


_PARSERS = {"image/png": _png, "image/jpeg": _jpeg, "image/gif": _gif, "image/webp": _webp}


# ---- is the whole file there? ---------------------------------------------------------------
# Without a decoder nobody can promise that a picture decodes, but the usual damage (a download
# cut short, a header with nothing behind it) shows in the container: each check below reads the
# structure, never the pixels, and costs at most one C-speed pass over the bytes.

def _png_damage(data: bytes) -> str:
    view = memoryview(data)
    pos, n = 8, len(data)
    seen_data = False
    for count in range(MAX_PNG_CHUNKS):
        if pos + 12 > n:
            return "it ends before the end of the image data"
        length = int.from_bytes(view[pos:pos + 4], "big")
        kind = bytes(view[pos + 4:pos + 8])
        end = pos + 12 + length
        if end > n:
            return "it ends before the end of the image data"
        if count == 0 and (kind != b"IHDR" or length != 13):
            return "its PNG header is damaged"
        if kind[:1].isupper():              # critical chunks: the ones a decoder cannot skip
            if zlib.crc32(view[pos + 4:end - 4]) != int.from_bytes(view[end - 4:end], "big"):
                return "its image data fails the PNG checksum"
        if kind == b"IDAT" and not seen_data:
            seen_data = True
            head = bytes(view[pos + 8:pos + 10])
            if len(head) < 2 or head[0] & 0x0F != 8 or int.from_bytes(head, "big") % 31:
                return "its image data is not valid"
        if kind == b"IEND":
            return "" if seen_data else "it has no image data"
        pos = end
    return "it has too many PNG chunks to check"


def _jpeg_damage(data: bytes) -> str:
    size, scan = _jpeg_walk(data)
    if size is None or scan < 0:
        return "it has no image data"
    if data.rfind(b"\xff\xd9") < scan:
        return "it ends before the end of the image data"
    return ""


def _gif_damage(data: bytes) -> str:
    if len(data) < 14:
        return "it has no image data"
    tail = bytes(data[-1024:]).rstrip(b"\x00")
    return "" if tail.endswith(b";") else "it ends before the end of the image data"


def _webp_damage(data: bytes) -> str:
    declared = int.from_bytes(data[4:8], "little") + 8
    if declared > len(data):
        return "it ends before the end of the image data"
    chunk = int.from_bytes(data[16:20], "little")
    if 20 + chunk > len(data):
        return "it ends before the end of the image data"
    return ""


_DAMAGE = {"image/png": _png_damage, "image/jpeg": _jpeg_damage, "image/gif": _gif_damage,
           "image/webp": _webp_damage}


def damage(data: bytes) -> str:
    """Why the file cannot be a whole picture of its type ('' = nothing wrong was found).
    For data that ``sniff`` and ``dimensions`` accept."""
    check = _DAMAGE.get(sniff(data))
    if check is None:
        return "it is not a %s image" % ACCEPTED
    try:
        return check(data)
    except (IndexError, ValueError):
        return "it is damaged"


def dimensions(data: bytes) -> tuple[int, int] | None:
    """(width, height) in pixels from the header, or None when it cannot be read."""
    parser = _PARSERS.get(sniff(data))
    if parser is None:
        return None
    try:
        size = parser(data)
    except (IndexError, ValueError):
        return None
    if size is None or size[0] <= 0 or size[1] <= 0:
        return None
    return size


def inspect(data: bytes, max_bytes: int = MAX_IMAGE_BYTES) -> ImageInfo:
    """Identify ``data`` or say why it is not acceptable."""
    if not data:
        raise ImageError("it is empty")
    if len(data) > max_bytes:
        raise ImageError("it is %s; the limit is %s" % (human_size(len(data)), human_size(max_bytes)))
    mime = sniff(data)
    if not mime:
        raise ImageError("it is not a %s image (judged by its content, not its name)" % ACCEPTED)
    size = dimensions(data)
    if size is None:
        raise ImageError("its %s header is damaged or incomplete" % LABELS[mime])
    wrong = damage(data)
    if wrong:
        raise ImageError("the file is damaged or incomplete (%s)" % wrong)
    return ImageInfo(mime, size[0], size[1], len(data))


def human_size(n: int) -> str:
    if n < 1024:
        return "%d bytes" % n
    if n < 1024 * 1024:
        return "%.0f KB" % (n / 1024)
    text = "%.1f" % (n / (1024 * 1024))
    return (text[:-2] if text.endswith(".0") else text) + " MB"
