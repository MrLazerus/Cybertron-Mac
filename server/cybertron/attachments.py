"""Pictures the user attaches to a chat message (SPEC 4.7 "Pictures").

* ``read_multipart`` parses ``POST /api/programs/{id}/messages`` sent as ``multipart/form-data``
  (field ``text`` plus up to ``MAX_IMAGES`` parts named ``image``), streaming each part with a
  hard size cap, and validates every picture by its bytes.
* ``provider_problem`` is the per-provider cap: what the model API behind a provider row would
  reject. There is no imaging library here, so an oversized picture is refused, never resized.
* ``deliver`` saves the pictures into the program's inbox through programd, like a Files-tab upload.
* ``attachment_note`` is the text the model is given about them.
"""

from __future__ import annotations

import asyncio
import math
import re
import secrets
from datetime import datetime, timezone
from typing import Any

from aiohttp import MultipartReader, web

from cybertron_common import images as imagelib

from .api_util import ApiError

MAX_IMAGES = 8                              # per message
MAX_IMAGE_BYTES = imagelib.MAX_IMAGE_BYTES  # each, as uploaded
MAX_TEXT_BYTES = 400_000                    # the text field (100 000 chars of UTF-8)
MAX_NAME_CHARS = 120
# The whole request body, declared (Content-Length) or not (chunked): the parts at their caps plus
# room for boundaries and part headers.
MAX_BODY_BYTES = MAX_IMAGES * MAX_IMAGE_BYTES + MAX_TEXT_BYTES + 256 * 1024
MAX_PART_HEAD_BYTES = 16 * 1024             # a boundary line and one part's headers
_PART_SLACK = 256 * 1024                    # read-ahead past a part's cap before _read_part refuses it
DELIVERY_TIMEOUT_S = 30

# Anthropic Messages API (docs: build-with-claude/vision, "Request limits"): 10 MB per image
# *base64-encoded* on the Claude API, at most 8000x8000 px; requests with more than 20 images
# get a stricter pixel limit, which the runtime never reaches (see runtime.MAX_*_IN_REQUEST).
# Base64 turns 3 bytes into 4 characters, so 10 MB of base64 is 7.5 MB of picture.
ANTHROPIC_MAX_B64_CHARS = 10_000_000
ANTHROPIC_MAX_BYTES = ANTHROPIC_MAX_B64_CHARS // 4 * 3
ANTHROPIC_MAX_PIXELS = 8000
# The same page: an image costs ceil(w/28) * ceil(h/28) visual tokens, capped by the model's
# resolution tier (4784 on the high-resolution tier, the larger of the two).
VISUAL_PATCH = 28
VISUAL_TOKENS_MAX = 4784
VISUAL_TOKENS_DEFAULT = 1500                # when the size of a picture is not known

_NAME_BAD = re.compile(r"[\x00-\x1f\x7f]+")


def image_tokens(width: Any, height: Any) -> int:
    """Estimated prompt tokens of one picture."""
    try:
        w, h = int(width), int(height)
    except (TypeError, ValueError):
        return VISUAL_TOKENS_DEFAULT
    if w <= 0 or h <= 0:
        return VISUAL_TOKENS_DEFAULT
    return min(math.ceil(w / VISUAL_PATCH) * math.ceil(h / VISUAL_PATCH), VISUAL_TOKENS_MAX)


def provider_problem(protocol: str, size: int, width: int | None, height: int | None) -> str | None:
    """Why the API behind a provider of this protocol would refuse a picture (None: it would
    not, as far as its documented limits go). OpenAI-compatible servers publish no common
    limit, so for them only the upload cap applies."""
    if protocol != "anthropic":
        return None
    if size > ANTHROPIC_MAX_BYTES:
        return ("it is %s, and the Anthropic API takes at most %s per image (10 MB once base64-encoded)"
                % (imagelib.human_size(size), imagelib.human_size(ANTHROPIC_MAX_BYTES)))
    if width and height and max(width, height) > ANTHROPIC_MAX_PIXELS:
        return ("it is %dx%d px, and the Anthropic API takes at most %dx%d px"
                % (width, height, ANTHROPIC_MAX_PIXELS, ANTHROPIC_MAX_PIXELS))
    return None


def clean_name(raw: Any, fallback: str) -> str:
    """The name the user's file had, for display only (never used as a path)."""
    name = _NAME_BAD.sub(" ", str(raw or "")).replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name[:MAX_NAME_CHARS] or fallback


def _label(index: int, name: str) -> str:
    return 'Image %d ("%s")' % (index, name) if name else "Image %d" % index


def check_image(data: bytes, index: int, name: str = "") -> dict:
    """Validated attachment: ``{data, mime, name, size, width, height}``. Raises ApiError."""
    if len(data) > MAX_IMAGE_BYTES:
        raise ApiError(413, "%s is larger than %s." % (_label(index, name), imagelib.human_size(MAX_IMAGE_BYTES)))
    try:
        info = imagelib.inspect(data, MAX_IMAGE_BYTES)
    except imagelib.ImageError as exc:
        raise ApiError(400, "%s cannot be attached: %s. Only %s images can be attached."
                       % (_label(index, name), exc, imagelib.ACCEPTED))
    return {"data": data, "mime": info.mime, "name": clean_name(name, "image-%d.%s" % (index, info.ext)),
            "size": info.size, "width": info.width, "height": info.height}


class _CappedStream:
    """The request body as ``aiohttp.MultipartReader`` reads it, with every byte counted.

    ``request.multipart()`` reads the raw payload, which ``client_max_size`` does not bound, and
    the reader itself keeps every header line of a part until a blank line comes. So the number
    of bytes that may be read is set from outside (``allow``) before each step, and reading past
    it ends the request with ``self.error``. This also holds when there is no Content-Length
    (a chunked body)."""

    def __init__(self, stream: Any, ceiling: int, error: ApiError) -> None:
        self._stream = stream
        self._ceiling = ceiling         # the whole body
        self._limit = ceiling           # the step in progress
        self.total = 0
        self.error = error

    def allow(self, extra: int) -> None:
        """The step that starts now may read ``extra`` more bytes."""
        self._limit = min(self._ceiling, self.total + extra)

    def _count(self, data: bytes) -> bytes:
        self.total += len(data)
        if self.total > self._limit:
            raise self.error
        return data

    async def readline(self) -> bytes:
        return self._count(await self._stream.readline())

    async def read(self, n: int = -1) -> bytes:
        return self._count(await self._stream.read(n))

    async def readany(self) -> bytes:
        return self._count(await self._stream.readany())

    async def readchunk(self) -> tuple[bytes, bool]:
        data, end = await self._stream.readchunk()
        return self._count(data), end

    async def readexactly(self, n: int) -> bytes:
        return self._count(await self._stream.readexactly(n))

    def unread_data(self, data: bytes) -> None:
        self.total -= len(data)
        self._stream.unread_data(data)

    def at_eof(self) -> bool:
        return self._stream.at_eof()


async def _read_part(part: Any, limit: int, too_big: ApiError) -> bytes:
    buf = bytearray()
    while True:
        chunk = await part.read_chunk(64 * 1024)
        if not chunk:
            return bytes(buf)
        buf += chunk
        if len(buf) > limit:
            raise too_big


async def read_multipart(request: web.Request) -> tuple[str, list[dict]]:
    """``(text, images)`` of a multipart message post. Nothing is trusted: sizes are enforced
    while reading (the whole body, each part, and what lies between the parts: boundaries and
    part headers), the picture type comes from the bytes, unknown and repeated fields are
    refused. So the request ends after at most one ``text`` and MAX_IMAGES ``image`` parts,
    whether or not it declared its length."""
    too_much = ApiError(413, "Too much attached: at most %d images of %s each."
                        % (MAX_IMAGES, imagelib.human_size(MAX_IMAGE_BYTES)))
    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        raise too_much
    body = _CappedStream(request.content, MAX_BODY_BYTES, too_much)
    invalid = ApiError(400, "Invalid multipart body")
    try:
        reader = MultipartReader(request.headers, body)
    except (ValueError, AssertionError, KeyError, TypeError):
        raise invalid
    text: str | None = None
    images: list[dict] = []
    try:
        while True:
            body.error = invalid                        # between parts: a boundary and a few header lines
            body.allow(MAX_PART_HEAD_BYTES)
            part = await reader.next()
            if part is None:
                break
            if not hasattr(part, "read_chunk"):         # a nested multipart
                raise invalid
            body.error = too_much
            if part.name == "text":
                if text is not None:
                    raise ApiError(400, "Only one 'text' field can be sent.")
                body.allow(MAX_TEXT_BYTES + _PART_SLACK)
                raw = await _read_part(part, MAX_TEXT_BYTES, ApiError(400, "text is too long"))
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise ApiError(400, "text must be UTF-8")
            elif part.name == "image":
                index = len(images) + 1
                if index > MAX_IMAGES:
                    raise ApiError(400, "At most %d images can be attached to one message." % MAX_IMAGES)
                name = clean_name(part.filename, "")
                body.allow(MAX_IMAGE_BYTES + _PART_SLACK)
                data = await _read_part(part, MAX_IMAGE_BYTES, ApiError(
                    413, "%s is larger than %s." % (_label(index, name), imagelib.human_size(MAX_IMAGE_BYTES))))
                images.append(check_image(data, index, name))
            else:
                raise ApiError(400, "Unknown form field (expected 'text' and 'image')")
    except ApiError:
        raise
    except (ValueError, AssertionError, asyncio.IncompleteReadError):
        raise invalid
    return text or "", images


def inbox_name(index: int, ext: str, stamp: str | None = None, token: str | None = None) -> str:
    """A generated file name for the inbox: nothing of the user's file name goes into a path."""
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return "chat-%s-%s-%d.%s" % (stamp, token or secrets.token_hex(3), index, ext)


def _saved_path(result: Any, name: str) -> str:
    """Where programd says the file went. programd runs as the program, so its answer is only believed when
    it names the file we asked for; otherwise the documented default location is shown."""
    path = result.get("path") if isinstance(result, dict) else None
    if (isinstance(path, str) and len(path) <= 1024 and path.startswith("/") and path.endswith("/" + name)
            and not _NAME_BAD.search(path)):
        return path
    return "~/.cybertron/inbox/" + name


async def deliver(programd: Any, slug: str, images: list[dict]) -> str:
    """Save each picture into the program's inbox (sets ``image["path"]``, None when it could not
    be saved). Returns '' or the reason of the first failure. Never raises: the message goes
    through either way."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    token = secrets.token_hex(3)
    reason = ""
    for index, image in enumerate(images, 1):
        image["path"] = None
        if reason:
            continue                        # the desktop is down: one failed attempt is enough
        name = inbox_name(index, imagelib.EXTENSIONS[image["mime"]], stamp, token)
        try:
            result = await asyncio.wait_for(programd.write_file(slug, name, image["data"]), DELIVERY_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            reason = "the desktop did not answer in time"
        except Exception as exc:            # ProgramdError and anything a broken socket raises
            status = getattr(exc, "status", None)
            reason = "the desktop is not running" if status == 503 else (
                " ".join(str(getattr(exc, "message", "") or exc).split())[:200] or exc.__class__.__name__)
        else:
            image["path"] = _saved_path(result, name)
    return reason


def attachment_note(images: list[dict], reason: str = "") -> str:
    """What the model is told about the pictures of a message, whatever it can see: how many
    there are and where the files are."""
    count = len(images)
    noun = "1 image" if count == 1 else "%d images" % count
    saved = [image["path"] for image in images if image.get("path")]
    lines = ["[The user attached %s to this message.]" % noun]
    if saved:
        lines.append("[Saved on your computer, for tools and scripts: %s]" % ", ".join(saved))
    missing = count - len(saved)
    why = " (%s)" % reason if reason else ""
    if missing and not saved:
        lines.append("[%s could not be saved to your inbox%s, so there %s for tools to use.]" % (
            "It" if count == 1 else "They", why, "is no file" if count == 1 else "are no files"))
    elif missing:
        lines.append("[%d of them could not be saved to your inbox%s.]" % (missing, why))
    return "\n".join(lines)
