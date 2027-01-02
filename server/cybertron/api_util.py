"""Helpers shared by the api_*.py route modules."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable

from aiohttp import web

from .gridctl import UPGRADE_RUNNING

log = logging.getLogger("cybertron.api")


class ApiError(Exception):
    """Raised by handlers/services; the error middleware turns it into {"error": message}, and
    {"error": message, "code": code} for the errors SPEC 4.3 gives a code."""

    def __init__(self, status: int, message: str, headers: dict | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or {}
        self.code = code


def json_response(data: Any, status: int = 200, headers: dict | None = None) -> web.Response:
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)
    return web.Response(text=body, status=status, content_type="application/json", headers=headers)


def error_response(status: int, message: str, headers: dict | None = None, code: str | None = None) -> web.Response:
    return json_response({"error": message, **({"code": code} if code else {})}, status=status, headers=headers)


def get_ctx(request: web.Request):
    return request.app["ctx"]


def maintenance(ctx: Any) -> str:
    """Why nothing may be written for some minutes, because storage.py copies the database; "" when it may."""
    storage = getattr(ctx, "storage", None)
    return storage.maintenance() if storage is not None else ""


def refuse_while_frozen(ctx: Any) -> None:
    """While an upgrade copies the database or works on it, nothing is changed (api_update.py). Nor while its
    empty space is given back in one go (storage.py)."""
    updates = getattr(ctx, "updates", None)
    if updates is not None and updates.frozen():
        raise ApiError(409, UPGRADE_RUNNING)
    reason = maintenance(ctx)
    if reason:
        raise ApiError(409, reason)


def body_is_read(request: web.Request) -> None:
    """Call this when the whole body of a change is there: receiving it takes as long as the browser likes, and
    the upgrade may have got that far since auth_middleware looked."""
    if request.get("changes"):
        refuse_while_frozen(get_ctx(request))


async def read_json(request: web.Request, *, allow_empty: bool = False) -> dict:
    """Parse a JSON object body. Size is bounded by the app's client_max_size."""
    try:
        raw = await request.read()
    except web.HTTPRequestEntityTooLarge:
        raise ApiError(413, "Request body too large")
    body_is_read(request)
    if not raw.strip():
        if allow_empty:
            return {}
        raise ApiError(400, "JSON body required")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):        # not UTF-8, not JSON, or lists in lists without end
        raise ApiError(400, "Invalid JSON")
    if not isinstance(data, dict):
        raise ApiError(400, "JSON object expected")
    return data


def path_int(request: web.Request, name: str) -> int:
    try:
        value = int(request.match_info[name])
    except (KeyError, ValueError):
        raise ApiError(404, "Not found")
    if value < 0 or value > 2**62:
        raise ApiError(404, "Not found")
    return value


def query_int(request: web.Request, name: str, default: int | None, lo: int, hi: int) -> int | None:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ApiError(400, f"{name} must be an integer")
    return max(lo, min(hi, value))


def query_text(request: web.Request, name: str, max_len: int = 200) -> str:
    """A filter in the address; "" when it is not there."""
    value = request.query.get(name, "").strip()
    if len(value) > max_len or "\x00" in value:
        raise ApiError(400, f"{name} is not valid")
    return value


def require_program(request: web.Request, name: str = "id") -> dict:
    """The programs row addressed by the route, or 404."""
    program_id = path_int(request, name)
    row = get_ctx(request).db.one("SELECT * FROM programs WHERE id=?", (program_id,))
    if row is None:
        raise ApiError(404, "No such program")
    return row


# -- field validation -----------------------------------------------------------------------
def as_str(data: dict, key: str, *, max_len: int, required: bool = False, default: str = "",
           strip: bool = True) -> str:
    value = data.get(key)
    if value is None:
        if required:
            raise ApiError(400, f"{key} is required")
        return default
    if not isinstance(value, str):
        raise ApiError(400, f"{key} must be a string")
    if strip:
        value = value.strip()
    if required and not value:
        raise ApiError(400, f"{key} is required")
    if len(value) > max_len:
        raise ApiError(400, f"{key} is too long (max {max_len} characters)")
    if "\x00" in value:
        raise ApiError(400, f"{key} contains an invalid character")
    return value


def as_bool(data: dict, key: str, default: bool = False) -> bool:
    value = data.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ApiError(400, f"{key} must be true or false")


def as_int(data: dict, key: str, default: int, lo: int, hi: int) -> int:
    value = data.get(key)
    if value is None:
        return default
    # is_integer() is also False for the NaN and Infinity that json.loads accepts; int() fails on them.
    if isinstance(value, bool) or not (isinstance(value, int) or (isinstance(value, float) and value.is_integer())):
        raise ApiError(400, f"{key} must be an integer")
    value = int(value)
    if value < lo or value > hi:
        raise ApiError(400, f"{key} must be between {lo} and {hi}")
    return value


async def runtime_call(awaitable: Awaitable[Any], what: str = "runtime") -> Any:
    """Await a Runtime method and translate its failures into API errors.

    Runtime raises plain exceptions; an exception may carry an int ``status`` attribute to pick
    the HTTP code, and then also a text ``code`` for the answer (SPEC 4.3, errors with a code).
    Otherwise: LookupError -> 404, PermissionError -> 403, ValueError -> 400, RuntimeError (e.g.
    kill switch on) -> 409.
    """
    try:
        return await awaitable
    except ApiError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        status = getattr(exc, "status", None)
        message = str(exc) or exc.__class__.__name__
        if isinstance(exc, KeyError) and exc.args:
            message = str(exc.args[0])
        if isinstance(status, int) and 400 <= status <= 599:
            code = getattr(exc, "code", None)       # a number elsewhere (MCP, HTTP errors): not meant for the answer
            raise ApiError(status, message, code=code if isinstance(code, str) else None)
        if isinstance(exc, LookupError):
            raise ApiError(404, message)
        if isinstance(exc, PermissionError):
            raise ApiError(403, message)
        if isinstance(exc, ValueError):
            raise ApiError(400, message)
        if isinstance(exc, NotImplementedError):
            raise ApiError(501, message)
        if isinstance(exc, RuntimeError):
            raise ApiError(409, message)
        log.exception("%s failed", what)
        raise ApiError(500, f"{what} failed: {message}")
