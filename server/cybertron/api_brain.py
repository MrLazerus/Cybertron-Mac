"""Brain file routes, per program and shared (SPEC 4.3)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile

from aiohttp import web

from . import audience, brain_import
from .api_core import kill_on
from .api_util import (
    ApiError, as_bool, body_is_read, get_ctx, json_response, read_json, require_program, runtime_call,
)
from .brain import BUDGET_CHARS, MODES, BrainError, BrainNotFound, valid_name

log = logging.getLogger("cybertron.api")

_CHUNK = 64 * 1024
_TOO_BIG = "The archive is larger than %d MB" % (brain_import.MAX_ARCHIVE_BYTES // (1024 * 1024))


def _name(request: web.Request) -> str:
    name = request.match_info.get("name", "")
    if not valid_name(name):
        raise ApiError(400, "Invalid file name. Use letters, digits, spaces, . _ - and end with .md")
    return name


def _scope(request: web.Request) -> tuple[int, str]:
    """(program id or 0 for shared, audit label)."""
    if "id" in request.match_info:
        row = require_program(request)
        return row["id"], row["slug"]
    return 0, "shared"


def _wrap(exc: BrainError) -> ApiError:
    return ApiError(404 if isinstance(exc, BrainNotFound) else 400, str(exc))


def _file_reply(ctx, program_id: int, name: str, status: int = 200) -> web.Response:
    info = ctx.brain.info(program_id, name)
    return json_response({**info, "content": ctx.brain.read(program_id, name)}, status=status)


async def list_brain(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program_id, _ = _scope(request)
    try:
        # A program's list holds the shared files shared with it only (audience.py).
        files = (ctx.brain.list(program_id) + ctx.brain.list_shared_for(program_id)) if program_id else ctx.brain.list_shared()
        always = ctx.brain.always_chars(program_id)
    except BrainError as exc:
        raise _wrap(exc)
    return json_response({"files": files, "always_chars": always, "budget_chars": BUDGET_CHARS})


async def get_brain_file(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program_id, _ = _scope(request)
    try:
        return _file_reply(ctx, program_id, _name(request))
    except BrainError as exc:
        raise _wrap(exc)


async def put_brain_file(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program_id, label = _scope(request)
    name = _name(request)
    data = await read_json(request)
    content = data.get("content")
    if content is not None and not isinstance(content, str):
        raise ApiError(400, "content must be text")
    mode = data.get("mode")
    if mode is not None and mode not in MODES:
        raise ApiError(400, "mode must be 'always' or 'reference'")
    enabled = as_bool(data, "enabled") if data.get("enabled") is not None else None
    ids = _audience_arg(ctx, data) if not program_id and "audience" in data else _UNSET
    try:
        existed = ctx.brain.exists(program_id, name)
        if ids is not _UNSET and not existed:
            # A new shared file is restricted before its text exists, never shared with all first.
            audience.put(ctx.db, audience.BRAIN, name, ids)
        elif ids is not _UNSET and name not in {f["name"] for f in ctx.brain.list_shared()}:
            # Exists only under another letter case (case-insensitive file system): change nothing.
            raise ApiError(404, f"No brain file named {name}")
        if content is not None or not existed:
            ctx.brain.write(program_id, name, content or "")
        if mode is not None or enabled is not None:
            ctx.brain.set_meta(program_id, name, mode=mode, enabled=enabled)
        if ids is not _UNSET:
            ctx.brain.set_audience(name, ids)
        detail = {"scope": label, "name": name, "mode": mode, "enabled": enabled}
        if ids is not _UNSET:
            detail["audience"] = ids
        ctx.audit.log("user", "brain.write" if content is not None or not existed else "brain.meta", detail)
        return _file_reply(ctx, program_id, name, 200 if existed else 201)
    except BrainError as exc:
        raise _wrap(exc)


_UNSET = object()


def _audience_arg(ctx, data: dict) -> list[int] | None:
    try:
        return audience.clean(ctx.db, data.get("audience"))
    except audience.AudienceError as exc:
        raise ApiError(400, str(exc))


async def put_shared_audience(request: web.Request) -> web.Response:
    """``PUT /api/brain/shared/{name}/audience {"audience": null | [program ids]}``: who a shared
    file is shared with. Takes effect with the next prompt and the next brain tool call."""
    ctx = get_ctx(request)
    name = _name(request)
    data = await read_json(request)
    if "audience" not in data:
        raise ApiError(400, "audience is required: null (every program) or a list of program ids")
    ids = _audience_arg(ctx, data)
    previous = audience.get(ctx.db, audience.BRAIN, name)
    try:
        info = ctx.brain.set_audience(name, ids)
    except BrainError as exc:
        raise _wrap(exc)
    ctx.audit.log("user", "brain.audience", {"name": name, "from": previous, "to": ids})
    return json_response({**info, "content": ctx.brain.read(0, name)})


async def delete_brain_file(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program_id, label = _scope(request)
    name = _name(request)
    try:
        ctx.brain.delete(program_id, name)
    except BrainError as exc:
        raise _wrap(exc)
    ctx.audit.log("user", "brain.delete", {"scope": label, "name": name})
    return json_response({"ok": True})


# -- zip import -------------------------------------------------------------------------------
async def import_brain(request: web.Request) -> web.Response:
    """POST .../brain/import?filename=<name>.zip with the raw archive as the body (like the
    Files upload: streamed, so the JSON body limit does not apply)."""
    ctx = get_ctx(request)
    row = require_program(request) if "id" in request.match_info else None
    program_id, label = (row["id"], row["slug"]) if row else (0, "shared")
    filename = request.query.get("filename", "")
    if len(filename) > 300 or "\x00" in filename:
        raise ApiError(400, "Invalid file name")
    archive = brain_import.archive_name(filename)
    length = request.content_length
    if length is not None and length > brain_import.MAX_ARCHIVE_BYTES:
        raise ApiError(413, _TOO_BIG)
    loop = asyncio.get_running_loop()
    # The name of the temporary file is ours; nothing from the request or the archive is in it.
    fd, tmp = tempfile.mkstemp(prefix=".brain-import-", suffix=".zip", dir=str(ctx.data_dir))
    delivered = False
    try:
        with contextlib.ExitStack() as stack:
            if row:
                stack.enter_context(ctx.review.importing(program_id))    # a first-start review waits
            size = 0
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                async for chunk in request.content.iter_chunked(_CHUNK):
                    size += len(chunk)
                    if size > brain_import.MAX_ARCHIVE_BYTES:
                        raise ApiError(413, _TOO_BIG)
                    fh.write(chunk)
            if size == 0:
                raise ApiError(400, "Not a zip archive (the upload is empty)")
            try:
                # One import per scope at a time: names are derived from a snapshot of the scope.
                async with ctx.review.import_lock(program_id):
                    body_is_read(request)           # in here: the import before this one may have taken a while
                    result = await loop.run_in_executor(None, brain_import.import_zip, ctx.brain, program_id, tmp, archive)
            except brain_import.ImportRejected as exc:
                raise ApiError(400, str(exc))
            except BrainError as exc:
                raise _wrap(exc)
            if row and ctx.db.one("SELECT id FROM programs WHERE id=?", (program_id,)):
                # Keep the original for the program: it unpacks and inspects it itself.
                result["archive"] = await loop.run_in_executor(
                    None, brain_import.keep_archive, ctx.data_dir, row["slug"], tmp, archive)
                delivered = await ctx.review.deliver(row)
            with contextlib.suppress(BrainError):
                ctx.brain.touch(program_id)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    ctx.audit.log("user", "brain.import", {"scope": label, "imported": len(result["imported"]),
                                           "skipped": len(result["skipped"]), "delivered": delivered})
    return json_response({**result, "delivered": delivered})


async def post_review(request: web.Request) -> web.Response:
    """Start the brain structure review now (the same run a first start does)."""
    ctx = get_ctx(request)
    row = require_program(request)
    if kill_on(ctx):
        raise ApiError(409, "The kill switch is on. Turn it off to run programs.")
    if ctx.review.busy(row["id"]):
        raise ApiError(409, "The program is busy. Wait for it to finish, or stop it, then start the review.")
    message = await runtime_call(ctx.review.start(row, manual=True), "brain review")
    # A review owed from the first start is settled by this one.
    ctx.db.x("UPDATE programs SET brain_review='done' WHERE id=? AND brain_review='pending'", (row["id"],))
    return json_response({"ok": True, "message": message})


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_post(r"/api/programs/{id:\d+}/brain/import", import_brain)
    r.add_post(r"/api/programs/{id:\d+}/brain/review", post_review)
    r.add_post("/api/brain/shared/import", import_brain)
    r.add_get(r"/api/programs/{id:\d+}/brain", list_brain)
    r.add_get(r"/api/programs/{id:\d+}/brain/{name}", get_brain_file)
    r.add_put(r"/api/programs/{id:\d+}/brain/{name}", put_brain_file)
    r.add_delete(r"/api/programs/{id:\d+}/brain/{name}", delete_brain_file)
    r.add_get("/api/brain/shared", list_brain)
    r.add_get("/api/brain/shared/{name}", get_brain_file)
    r.add_put("/api/brain/shared/{name}/audience", put_shared_audience)
    r.add_put("/api/brain/shared/{name}", put_brain_file)
    r.add_delete("/api/brain/shared/{name}", delete_brain_file)
