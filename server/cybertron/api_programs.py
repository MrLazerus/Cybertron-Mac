"""Program routes: CRUD, desktop, control, chat, files (SPEC 4.3)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import posixpath
from urllib.parse import quote

from aiohttp import web

from cybertron_common import images as imagelib
from cybertron_common.clipboard import ClipboardTextError, encode_text

from . import attachments, serialize
from .programs import AVATAR_MAX_BYTES, AVATAR_TYPES
from .api_core import kill_on
from .api_util import (
    ApiError, as_str, body_is_read, get_ctx, json_response, path_int, query_int, read_json, require_program,
    runtime_call,
)
from .programd_client import ProgramdError, image_mime
from .runtime import user_images_that_fit

log = logging.getLogger("cybertron.api")

MAX_UPLOAD = 200 * 1024 * 1024
MAX_MESSAGE_CHARS = 100_000
_CHUNK = 64 * 1024


def _program_reply(program: dict, status: int = 200) -> web.Response:
    return json_response({"program": program, **program}, status=status)


def _action_reply(ctx, program_id: int) -> web.Response:
    return json_response({"ok": True, "program": ctx.programs.get(program_id)})


# -- CRUD ----------------------------------------------------------------------------------------
async def list_programs(request: web.Request) -> web.Response:
    return json_response({"programs": await get_ctx(request).programs.list_fresh()})


async def create_program(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program = await ctx.programs.create(await read_json(request))
    return _program_reply(program, 201)


async def put_order(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    data = await read_json(request)
    return json_response({"programs": ctx.programs.reorder(data.get("order"))})


async def get_program(request: web.Request) -> web.Response:
    program = await get_ctx(request).programs.get_fresh(path_int(request, "id"))
    if program is None:
        raise ApiError(404, "No such program")
    return _program_reply(program)


async def update_program(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    data = await read_json(request)
    ctx.programs.require_same(row)          # a request can arrive slowly
    return _program_reply(await ctx.programs.update(row["id"], data))


async def delete_program(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    await ctx.programs.delete(row["id"])
    return json_response({"ok": True})


# -- picture -------------------------------------------------------------------------------------------
async def get_avatar(request: web.Request) -> web.Response:
    """The program's picture (SPEC Deviations "Program picture"): the image headers of the chat
    pictures, ETag = the program's avatar_version, so a client asks with If-None-Match and an
    unchanged picture costs a 304."""
    ctx = get_ctx(request)
    row = require_program(request)
    pic = ctx.db.one("SELECT data, version FROM program_avatars WHERE program_id=?", (row["id"],))
    if pic is None or pic["data"] is None:
        raise ApiError(404, "This program has no picture")
    data = bytes(pic["data"])
    mime = imagelib.sniff(data)
    if mime not in AVATAR_TYPES:
        raise ApiError(404, "This program has no picture")
    return _image_response(request, data, mime)


async def put_avatar(request: web.Request) -> web.Response:
    """Raw body: the picture. Judged by its content, never by Content-Type."""
    ctx = get_ctx(request)
    row = require_program(request)
    if request.content_length is not None and request.content_length > AVATAR_MAX_BYTES:
        raise ApiError(413, "The picture is %s; the limit is %s" % (
            imagelib.human_size(request.content_length), imagelib.human_size(AVATAR_MAX_BYTES)))
    data = bytearray()
    async for chunk in request.content.iter_chunked(_CHUNK):
        data += chunk
        if len(data) > AVATAR_MAX_BYTES:
            raise ApiError(413, "The picture is larger than %s" % imagelib.human_size(AVATAR_MAX_BYTES))
    body_is_read(request)
    if not data:
        raise ApiError(400, "The upload is empty")
    return _action_reply_program(ctx.programs.set_avatar(row["id"], bytes(data)))


async def delete_avatar(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    return _action_reply_program(ctx.programs.remove_avatar(row["id"]))


def _action_reply_program(program: dict) -> web.Response:
    return json_response({"ok": True, "program": program})


# -- desktop / control -----------------------------------------------------------------------------
async def post_desktop(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    data = await read_json(request)
    program = await ctx.programs.desktop_action(row["id"], data.get("action"))
    return json_response({"ok": True, "program": program})


async def post_control(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    data = await read_json(request)
    holder = data.get("holder")
    if holder not in ("user", "program"):
        raise ApiError(400, "holder must be 'user' or 'program'")
    await runtime_call(ctx.runtime.set_control(row["id"], holder), "control change")
    ctx.audit.log("user", "desktop.control", {"slug": row["slug"], "holder": holder})
    ctx.vnc.control_changed(ctx, row["id"], row["slug"], holder)
    ctx.programs.publish(row["id"])
    return _action_reply(ctx, row["id"])


def _require_user_control(ctx, program_id: int) -> None:
    if ctx.runtime.status(program_id).get("control") != "user":
        raise ApiError(409, "Take control of the desktop first")


async def post_clipboard(request: web.Request) -> web.Response:
    """The user's clipboard onto the desktop's: JSON ``{"text"}``, or a picture as the raw body.
    The picture is read from the stream under its own 10 MiB cap (the app's 4 MB limit is for
    request.read()). Its content is never logged or audited."""
    ctx = get_ctx(request)
    row = require_program(request)
    _require_user_control(ctx, row["id"])       # before megabytes are read for nothing
    if request.content_type == "application/json":
        text = (await read_json(request)).get("text")
        if not isinstance(text, str):
            raise ApiError(400, "text must be a string")
        try:
            data, mime = encode_text(text), "text/plain"
        except ClipboardTextError as exc:
            raise ApiError(413 if exc.too_large else 400, str(exc))
    elif request.content_type in imagelib.EXTENSIONS:
        too_big = ApiError(413, "The image is larger than %s" % imagelib.human_size(imagelib.MAX_IMAGE_BYTES))
        if request.content_length is not None and request.content_length > imagelib.MAX_IMAGE_BYTES:
            raise too_big
        body = bytearray()
        async for chunk in request.content.iter_chunked(_CHUNK):
            body += chunk
            if len(body) > imagelib.MAX_IMAGE_BYTES:
                raise too_big
        body_is_read(request)
        image = attachments.check_image(bytes(body), 1)
        data, mime = image["data"], image["mime"]
    else:
        raise ApiError(415, "Only text and %s images can be pasted" % imagelib.ACCEPTED)
    _require_user_control(ctx, row["id"])       # it may have been handed back during the upload
    try:
        result = await ctx.programd.set_clipboard(row["slug"], data, mime)
    except ProgramdError as exc:
        raise _programd_api_error(exc)
    ctx.audit.log("user", "clipboard.paste", {"slug": row["slug"], "type": mime, "size": len(data)})
    return json_response({"ok": True, "type": mime, "size": len(data), "saved_path": result.get("saved_path")})


async def get_screenshot(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    data, mime = await ctx.programs.screenshot(row["id"], row["slug"])
    return web.Response(body=data, content_type=mime, headers={"Cache-Control": "no-store"})


# -- chat --------------------------------------------------------------------------------------------
async def list_messages(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    limit = query_int(request, "limit", 100, 1, 500)
    before = query_int(request, "before", None, 1, 2**62)
    sql = f"SELECT {serialize.MESSAGE_COLUMNS} FROM messages WHERE program_id=?"
    params: list = [row["id"]]
    if before is not None:
        sql += " AND id < ?"
        params.append(before)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit + 1)
    rows = ctx.db.q(sql, params)
    has_more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    messages = [serialize.message(r) for r in serialize.attach_images(ctx.db, rows)]
    # A message that is streaming right now: the stored text lags by up to two seconds. Serve
    # what has been published as deltas so far, so the client can join the next delta by offset.
    live_fn = getattr(ctx.runtime, "live_messages", None)
    live = live_fn(row["id"]) if live_fn is not None else {}
    if live:
        for message in messages:
            text = live.get(message["id"])
            if text is not None:
                message.update(content=text["content"], reasoning=text["reasoning"], streaming=True)
    return json_response({"messages": messages, "has_more": has_more})


def _refuse_pictures(ctx, program_id: int) -> None:
    """What Runtime.submit refuses too, but before megabytes are read, and before the pictures are put into the
    program's inbox, for a message that it will not get."""
    if kill_on(ctx):
        raise ApiError(409, "The kill switch is on. Turn it off to run programs.")
    held = ctx.runtime.message_held(program_id)
    if held:
        raise ApiError(409, held)


async def post_message(request: web.Request) -> web.Response:
    """A chat message: JSON ``{"text"}``, or ``multipart/form-data`` with a ``text`` field and
    up to 8 ``image`` parts (SPEC 4.3). Multipart rather than base64 in JSON: pictures are
    streamed part by part under their own size cap instead of raising the 4 MB JSON limit to
    over 100 MB for every route, and the CSRF header and Origin checks apply as to any POST."""
    ctx = get_ctx(request)
    row = require_program(request)
    if request.content_type != "multipart/form-data":
        data = await read_json(request)
        text = as_str(data, "text", max_len=MAX_MESSAGE_CHARS, required=True)
        if kill_on(ctx):
            raise ApiError(409, "The kill switch is on. Turn it off to run programs.")
        message = await runtime_call(ctx.runtime.submit(row["id"], text), "message")
        return json_response({"ok": True, "message": message})

    _refuse_pictures(ctx, row["id"])
    text, images = await attachments.read_multipart(request)
    body_is_read(request)
    text = as_str({"text": text}, "text", max_len=MAX_MESSAGE_CHARS)
    if not images:
        if not text:
            raise ApiError(400, "text is required")
        message = await runtime_call(ctx.runtime.submit(row["id"], text), "message")
        return json_response({"ok": True, "message": message})
    vision, protocol, context_tokens = ctx.runtime.vision_info(row["id"])
    seen = 0
    if vision:
        # No imaging library, so nothing can be scaled down here: what the model's API would
        # reject is refused now, with the reason, instead of failing the run later.
        for index, image in enumerate(images, 1):
            problem = attachments.provider_problem(protocol, image["size"], image["width"], image["height"])
            if problem:
                raise ApiError(413, 'Image %d ("%s") cannot be sent to this program\'s model: %s. '
                                    "Make it smaller and attach it again." % (index, image["name"], problem))
        # The same rule the runtime applies to the newest message with pictures (select_images).
        seen = user_images_that_fit(
            [attachments.image_tokens(image["width"], image["height"]) for image in images], context_tokens)
    _refuse_pictures(ctx, row["id"])
    reason = await attachments.deliver(ctx.programd, row["slug"], images)
    saved = sum(1 for image in images if image.get("path"))
    ctx.audit.log("user", "message.images", {
        "slug": row["slug"], "count": len(images), "bytes": sum(image["size"] for image in images),
        "saved": saved, **({"not_saved": reason} if reason else {})})
    message = await runtime_call(
        ctx.runtime.submit(row["id"], text, images=images, delivery_error=reason), "message")
    notes = []
    if saved != len(images):
        notes.append("The images could not be saved to the program's inbox (%s). The message was still sent."
                     % (reason or "unknown reason"))
    if vision and seen < len(images):
        # Said now, not discovered from a puzzled answer: the model is told the same thing.
        notes.append("%s: pictures may take up to a quarter of this model's context window (%d tokens), and "
                     "these need more. %s Smaller pictures, fewer at a time, or a model with a larger context "
                     "window avoid this." % (
                         "The model will not see %s" % ("this image" if len(images) == 1 else "these images")
                         if not seen else "The model will only see the first %d of these %d images" % (seen, len(images)),
                         context_tokens,
                         "The files are in the program's inbox, where it can open them one at a time."
                         if saved else ""))
    return json_response({"ok": True, "message": message, "attachments": {
        "count": len(images), "saved": saved, "vision": vision, "seen": seen, "note": " ".join(notes)}})


async def post_stop(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    await runtime_call(ctx.runtime.stop(row["id"]), "stop")
    ctx.audit.log("user", "program.stop", {"slug": row["slug"]})
    ctx.programs.publish(row["id"])
    return _action_reply(ctx, row["id"])


async def post_model_test(request: web.Request) -> web.Response:
    """Would this program's model answer and call tools? Same provider and model as a real run."""
    ctx = get_ctx(request)
    row = require_program(request)
    try:
        result = await runtime_call(ctx.runtime.test_program_model(row["id"]), "model test")
    except ApiError as exc:
        if exc.status == 404:
            raise
        result = {"detail": exc.message}
    provider_id = result.get("provider_id")
    out = {
        "ok": bool(result.get("ok")),
        "tools_ok": bool(result.get("tools_ok")),
        "detail": ctx.guard.text(str(result.get("detail") or ""), row["id"]),
        "latency_ms": int(result.get("latency_ms") or 0),
        "provider_id": int(provider_id) if provider_id is not None else None,
        "provider_name": str(result.get("provider_name") or ""),
        "model": str(result.get("model") or ""),
        "override": bool(result.get("override")),
    }
    ctx.audit.log("user", "program.model_test", {"slug": row["slug"], "ok": out["ok"]})
    return json_response(out)


async def post_pause(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    await ctx.programs.set_paused(row["id"], True)
    return _action_reply(ctx, row["id"])


async def post_resume(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    await ctx.programs.set_paused(row["id"], False)
    return _action_reply(ctx, row["id"])


async def post_reset(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    await runtime_call(ctx.runtime.reset(row["id"]), "reset")
    ctx.audit.log("user", "program.reset", {"slug": row["slug"]})
    ctx.programs.publish(row["id"])
    return _action_reply(ctx, row["id"])


async def get_message_image(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    mid = path_int(request, "mid")
    msg = ctx.db.one("SELECT image FROM messages WHERE id=? AND program_id=?", (mid, row["id"]))
    if msg is None or msg["image"] is None:
        raise ApiError(404, "No image for that message")
    data = bytes(msg["image"])
    mime = image_mime(data)
    if not mime.startswith("image/"):
        raise ApiError(404, "No image for that message")
    return _image_response(request, data, mime)


# Stored pictures are served as what their bytes are (one of four raster types, never the type
# a client claimed), with sniffing off, and a policy that lets the response do nothing at all
# should a browser ever open it as a document.
#
# Row ids are not identities: SQLite hands the id of a deleted row out again, so after a
# conversation reset the same URL can name a different picture. Hence "no-cache" (a stored copy
# is only used after asking) with an ETag made from the bytes: an unchanged picture costs a 304.
_IMAGE_HEADERS = {
    "Cache-Control": "private, no-cache",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Content-Disposition": "inline",
}


def _image_response(request: web.Request, data: bytes, mime: str) -> web.Response:
    etag = '"%s"' % hashlib.sha256(data).hexdigest()[:32]
    headers = dict(_IMAGE_HEADERS, ETag=etag)
    asked = request.headers.get("If-None-Match", "")
    if etag in [tag.strip().removeprefix("W/") for tag in asked.split(",")]:
        return web.Response(status=304, headers=headers)
    return web.Response(body=data, content_type=mime, headers=headers)


async def get_message_attachment(request: web.Request) -> web.Response:
    """One picture the user attached to a message (SPEC 4.3)."""
    ctx = get_ctx(request)
    row = require_program(request)
    mid = path_int(request, "mid")
    image = ctx.db.one("SELECT data FROM message_images WHERE id=? AND message_id=? AND program_id=?",
                       (path_int(request, "iid"), mid, row["id"]))
    if image is None or image["data"] is None:
        raise ApiError(404, "No such image")
    data = bytes(image["data"])
    mime = imagelib.sniff(data)
    if not mime:
        raise ApiError(404, "No such image")
    return _image_response(request, data, mime)


# -- files -------------------------------------------------------------------------------------------
def _programd_api_error(exc: ProgramdError) -> ApiError:
    if exc.status == 503:
        return ApiError(503, "The desktop is not running")
    if 400 <= exc.status < 500:
        return ApiError(exc.status, exc.message)
    return ApiError(502, exc.message)


def _file_path(request: web.Request, required: bool) -> str:
    path = request.query.get("path", "")
    if len(path) > 4096 or "\x00" in path:
        raise ApiError(400, "Invalid path")
    if required and not path.strip():
        raise ApiError(400, "path is required")
    return path


async def list_files(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    try:
        listing = await ctx.programd.list_files(row["slug"], _file_path(request, False))
    except ProgramdError as exc:
        raise _programd_api_error(exc)
    return json_response(listing)


def _disposition(name: str) -> str:
    name = name.replace("\r", "").replace("\n", "") or "file"
    fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in name)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


async def get_file(request: web.Request) -> web.StreamResponse:
    ctx = get_ctx(request)
    row = require_program(request)
    path = _file_path(request, True)
    try:
        async with ctx.programd.open_file(row["slug"], path) as stream:
            # Program-written content is untrusted: always a download, never rendered in our origin.
            headers = {
                "Content-Type": "application/octet-stream",
                "Content-Disposition": _disposition(stream.name or posixpath.basename(path)),
                "Cache-Control": "no-store",
            }
            if stream.size is not None:
                headers["Content-Length"] = str(stream.size)
            response = web.StreamResponse(headers=headers)
            await response.prepare(request)
            # The declared size came from the program's side of the socket. Never put more bytes on
            # the wire than the Content-Length we sent (the surplus would be read by the browser
            # as the next response on this connection), and never leave a short body open.
            remaining = stream.size
            try:
                async for chunk in stream.chunks():
                    if remaining is not None:
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]
                        remaining -= len(chunk)
                    if chunk:
                        await response.write(chunk)
                    if remaining == 0:
                        break
                if remaining:
                    raise ConnectionError("file ended before its declared size")
                await response.write_eof()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Headers are already out; all we can do is cut the connection short.
                log.info("download of %s from %s aborted: %s", path, row["slug"], exc)
                if request.transport is not None:
                    request.transport.close()
            return response
    except ProgramdError as exc:
        raise _programd_api_error(exc)


async def put_file(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    path = _file_path(request, True)
    length = request.content_length
    if length is not None and length > MAX_UPLOAD:
        raise ApiError(413, "File is larger than 200 MB")
    state: dict = {"refused": None, "size": 0}

    async def body():
        try:
            async for chunk in request.content.iter_chunked(_CHUNK):
                state["size"] += len(chunk)
                if state["size"] > MAX_UPLOAD:
                    raise ApiError(413, "File is larger than 200 MB")
                yield chunk
            body_is_read(request)           # before the end: the program keeps nothing of an upload that breaks off
        except ApiError as exc:
            state["refused"] = exc          # the client may turn it into an error of its own
            raise

    try:
        result = await ctx.programd.write_file(row["slug"], path, body())
    except ProgramdError as exc:
        if state["refused"]:
            raise state["refused"]
        raise _programd_api_error(exc)
    except ApiError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if state["refused"]:
            raise state["refused"]
        log.exception("upload to %s failed", row["slug"])
        raise ApiError(502, f"Upload failed: {exc}")
    ctx.audit.log("user", "file.upload", {"slug": row["slug"], "path": path, "size": state["size"]})
    out = {"ok": True, "size": state["size"]}
    if isinstance(result, dict):
        out.update({k: v for k, v in result.items() if k in ("path", "size", "name")})
    return json_response(out)


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/programs", list_programs)
    r.add_post("/api/programs", create_program)
    r.add_put("/api/programs/order", put_order)
    r.add_get(r"/api/programs/{id:\d+}", get_program)
    r.add_put(r"/api/programs/{id:\d+}", update_program)
    r.add_delete(r"/api/programs/{id:\d+}", delete_program)
    r.add_get(r"/api/programs/{id:\d+}/avatar", get_avatar)
    r.add_put(r"/api/programs/{id:\d+}/avatar", put_avatar)
    r.add_delete(r"/api/programs/{id:\d+}/avatar", delete_avatar)
    r.add_post(r"/api/programs/{id:\d+}/desktop", post_desktop)
    r.add_post(r"/api/programs/{id:\d+}/control", post_control)
    r.add_post(r"/api/programs/{id:\d+}/clipboard", post_clipboard)
    r.add_get(r"/api/programs/{id:\d+}/screenshot", get_screenshot)
    r.add_get(r"/api/programs/{id:\d+}/messages", list_messages)
    r.add_post(r"/api/programs/{id:\d+}/messages", post_message)
    r.add_post(r"/api/programs/{id:\d+}/stop", post_stop)
    r.add_post(r"/api/programs/{id:\d+}/model-test", post_model_test)
    r.add_post(r"/api/programs/{id:\d+}/pause", post_pause)
    r.add_post(r"/api/programs/{id:\d+}/resume", post_resume)
    r.add_post(r"/api/programs/{id:\d+}/reset", post_reset)
    r.add_get(r"/api/programs/{id:\d+}/messages/{mid:\d+}/image", get_message_image)
    r.add_get(r"/api/programs/{id:\d+}/messages/{mid:\d+}/images/{iid:\d+}", get_message_attachment)
    r.add_get(r"/api/programs/{id:\d+}/files", list_files)
    r.add_get(r"/api/programs/{id:\d+}/file", get_file)
    r.add_put(r"/api/programs/{id:\d+}/file", put_file)
