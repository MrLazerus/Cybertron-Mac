"""Settings > Storage: sizes, cleaning up, giving empty space back (SPEC 4.3). The work is in storage.py."""

from __future__ import annotations

from aiohttp import web

from .api_util import ApiError, as_bool, as_int, as_str, get_ctx, json_response, read_json
from .storage import Storage
from .storage_data import WHAT
from .storage_limit import SIZES_MB

MAX_DAYS = 36500


def _storage(request: web.Request) -> Storage:
    return get_ctx(request).storage


def _answer(request: web.Request, status: int = 200) -> web.Response:
    return json_response(_storage(request).status(), status=status)


async def get_storage(request: web.Request) -> web.Response:
    return _answer(request)


async def post_measure(request: web.Request) -> web.Response:
    _storage(request).measure()
    return _answer(request, 202)


def _megabytes(data: dict) -> int:
    size = as_int(data, "limit_mb", 0, 0, 2**31)
    if size not in SIZES_MB:
        raise ApiError(400, "limit_mb must be one of %s" % ", ".join(map(str, SIZES_MB)))
    return size


async def post_preview(request: web.Request) -> web.Response:
    """Counts only. What is counted is taken away by the two routes below, which want the id of this answer."""
    data = await read_json(request)
    if "limit_mb" in data:
        return json_response(await _storage(request).preview_limit(_megabytes(data)))
    days = data.get("days")
    if not isinstance(days, dict) or not days or not set(days) <= set(WHAT) or None in days.values():
        raise ApiError(400, "days must say how old what is removed has to be: %s" % ", ".join(WHAT))
    programs = data.get("programs")
    if programs is not None and (not isinstance(programs, list) or not programs or len(programs) > 1000
                                 or any(isinstance(i, bool) or not isinstance(i, int) for i in programs)):
        raise ApiError(400, "programs must be a list of program ids")
    return json_response(await _storage(request).preview(
        {what: as_int(days, what, 0, 0, MAX_DAYS) for what in WHAT if what in days}, programs))


async def post_cleanup(request: web.Request) -> web.Response:
    data = await read_json(request)
    _storage(request).cleanup(as_str(data, "plan", max_len=100, required=True), as_bool(data, "compact"))
    return _answer(request, 202)


async def post_limit(request: web.Request) -> web.Response:
    data = await read_json(request)
    _storage(request).set_limit(as_str(data, "plan", max_len=100, required=True))
    return _answer(request, 202)


async def post_compact(request: web.Request) -> web.Response:
    await _storage(request).compact()
    return _answer(request, 202)


async def post_stop(request: web.Request) -> web.Response:
    _storage(request).stop()
    return _answer(request)


async def put_settings(request: web.Request) -> web.Response:
    """Only what removes nothing: switching the limit on, and lowering it, needs a preview (post_limit)."""
    storage = _storage(request)
    data = await read_json(request)
    if not data or not set(data) <= {"auto", "limit", "limit_mb"}:
        raise ApiError(400, "auto, limit or limit_mb expected")
    auto = as_bool(data, "auto") if "auto" in data else None
    limit = as_bool(data, "limit") if "limit" in data else None
    size = _megabytes(data) if "limit_mb" in data else None
    if (limit and not storage.limit.on) or (size is not None and (not storage.limit.on or size < storage.limit.megabytes)):
        raise ApiError(409, "This would remove details of tool steps. Look at the preview first.")
    if auto is not None and auto != storage.auto:
        storage.set_auto(auto)
    if limit is False and storage.limit.on:
        storage.limit.store(False)
        get_ctx(request).audit.log("user", "storage.limit", {"on": False})
    elif size is not None and size != storage.limit.megabytes:
        storage.limit.store(True, size)
        get_ctx(request).audit.log("user", "storage.limit", {"on": True, "mb": size})
    return _answer(request)


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/storage", get_storage)
    r.add_post("/api/storage/measure", post_measure)
    r.add_post("/api/storage/preview", post_preview)
    r.add_post("/api/storage/cleanup", post_cleanup)
    r.add_post("/api/storage/limit", post_limit)
    r.add_post("/api/storage/compact", post_compact)
    r.add_post("/api/storage/stop", post_stop)
    r.add_put("/api/storage/settings", put_settings)
