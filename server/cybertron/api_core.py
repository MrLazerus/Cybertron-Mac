"""Grid-wide routes: state, host usage, kill switch, approvals, audit and the SSE stream (SPEC 4.3, 4.4)."""

from __future__ import annotations

import asyncio
import logging
import platform
import socket

from aiohttp import web

from . import __version__, api_speech, serialize
from .api_util import (
    ApiError, as_bool, get_ctx, json_response, path_int, query_int, query_text, read_json, refuse_while_frozen,
    runtime_call,
)

log = logging.getLogger("cybertron.api")

HEARTBEAT_SECONDS = 15.0

try:
    from cybertron_common import paths as _paths

    _BROWSER_FILE = str(_paths.BROWSER_FILE)
except Exception:  # pragma: no cover
    _BROWSER_FILE = "/etc/cybertron/browser"


def kill_on(ctx) -> bool:
    return str(ctx.db.get_setting("kill", "0")).strip().lower() in ("1", "true", "on", "yes")


def browser_kind() -> str:
    """"chrome" or "chromium", from the path provision wrote (amd64 -> Chrome, arm64 -> Chromium)."""
    try:
        with open(_BROWSER_FILE, "r", encoding="utf-8") as fh:
            name = fh.readline().strip().lower()
    except OSError:
        name = ""
    if name:
        return "chromium" if "chromium" in name else "chrome"
    return "chrome" if platform.machine().lower() in ("x86_64", "amd64") else "chromium"


def pending_approvals(ctx) -> list[dict]:
    rows = ctx.db.q("SELECT * FROM approvals WHERE status='pending' ORDER BY id")
    return [serialize.approval(r) for r in serialize.attach_origins(ctx.db, rows)]


def list_providers(ctx) -> list[dict]:
    return [serialize.provider(r) for r in ctx.db.q("SELECT * FROM providers ORDER BY id")]


async def get_state(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    return json_response({
        "version": __version__,
        "kill": kill_on(ctx),
        "programs": await ctx.programs.list_fresh(),
        "providers": list_providers(ctx),
        "pending_approvals": pending_approvals(ctx),
        "browser": browser_kind(),
        "hostname": socket.gethostname(),
        **api_speech.grid_settings(ctx.db),     # {"speech": {...}} (GET/PUT /api/settings)
        "teams": ctx.teams.summary(),           # {"enabled", "needs_you"} (GET /api/teams has the rest)
        "gpu": ctx.gpu.summary(),               # {"available", "state"} (GET /api/gpu has the rest)
        # How the UI is protected (non-secret; shown in Settings): "none" = no login.
        **ctx.access.public(),
    })


def programs_running(ctx) -> int:
    """Programs whose desktop is up, from the cached desktop state (no probe is awaited)."""
    return sum(1 for r in ctx.db.q("SELECT slug FROM programs") if ctx.programs.desktop_cached(r["slug"]) == "running")


async def get_host(request: web.Request) -> web.Response:
    """Memory, CPU and disk use of the grid machine (Settings > About; hostinfo.py)."""
    ctx = get_ctx(request)
    return json_response(ctx.hostinfo.get(programs_running=programs_running(ctx)))


async def post_kill(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    data = await read_json(request)
    if "on" not in data:
        raise ApiError(400, "on is required")
    on = as_bool(data, "on")
    if not on:
        refuse_while_frozen(ctx)        # on and off differ only in the body, so auth.py lets both through
    # Recorded before anything is awaited: set_kill can take seconds when a run is slow to
    # unwind, and the log must show the switch even if this request dies meanwhile.
    ctx.audit.log("user", "grid.kill_on" if on else "grid.kill_off", "")
    await runtime_call(ctx.runtime.set_kill(on), "kill switch")
    ctx.db.set_setting("kill", "1" if on else "0")
    ctx.events.publish("grid.updated", {"kill": on})
    for row in ctx.db.q("SELECT id FROM programs"):
        ctx.programs.publish(row["id"])
    return json_response({"ok": True, "kill": on})


async def get_approvals(request: web.Request) -> web.Response:
    return json_response({"approvals": pending_approvals(get_ctx(request))})


async def post_approval(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    approval_id = path_int(request, "id")
    data = await read_json(request)
    decision = data.get("decision")
    if decision not in ("approve", "deny"):
        raise ApiError(400, "decision must be 'approve' or 'deny'")
    always = as_bool(data, "always")
    row = ctx.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if row is None:
        raise ApiError(404, "No such approval")
    if row["status"] != "pending":
        raise ApiError(409, f"This approval is already {row['status']}")
    if ctx.code.owns(row):
        ctx.code.resolve(row, decision, always)
    else:
        await runtime_call(ctx.runtime.resolve_approval(approval_id, decision, always), "approval")
    row = ctx.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,)) or row
    return json_response({"ok": True, "approval": serialize.approval(*serialize.attach_origins(ctx.db, [row]))})


async def get_audit(request: web.Request) -> web.Response:
    limit = query_int(request, "limit", 200, 1, 2000)
    before = query_int(request, "before", None, 1, 2**62)
    return json_response({"entries": get_ctx(request).audit.entries(
        limit, before, query_text(request, "actor"), query_text(request, "action"))})


async def get_events(request: web.Request) -> web.StreamResponse:
    ctx = get_ctx(request)
    response = web.StreamResponse(headers={
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
    })
    response.enable_chunked_encoding()
    await response.prepare(request)
    sub = ctx.events.subscribe()
    try:
        await response.write(b"retry: 2000\n: connected\n\n")
        while True:
            try:
                frame = await sub.get(HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                await response.write(b": hb\n\n")
                continue
            if frame is None:
                break
            await response.write(frame)
    except (ConnectionError, asyncio.CancelledError):
        pass  # client went away / server shutting down
    except Exception:
        log.exception("event stream failed")
    finally:
        ctx.events.unsubscribe(sub)
    return response


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/state", get_state)
    r.add_get("/api/host", get_host)
    r.add_post("/api/kill", post_kill)
    r.add_get("/api/approvals", get_approvals)
    r.add_post(r"/api/approvals/{id:\d+}", post_approval)
    r.add_get("/api/audit", get_audit)
    r.add_get("/api/events", get_events)
