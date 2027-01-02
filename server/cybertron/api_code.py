"""Routes of the Code tab (SPEC 4.3): coding sessions, their messages and changes, the rules, the switch, and files to
look at and to edit."""

from __future__ import annotations

import posixpath

from aiohttp import web

from . import code_rules, code_store, code_teams, outside
from .api_util import ApiError, as_bool, as_int, as_str, get_ctx, json_response, path_int, query_int, query_text, read_json, require_program
from .code_agent import MAX_TEXT, MIN_CONTEXT

DEFAULT_FOLDER = "code"
PAGE = 300
MAX_SAVE = 1_000_000
MODES = ("build", "plan")


def _folder(data: dict) -> str:
    """A folder below the home folder. programd checks it again, with links followed."""
    raw = as_str(data, "folder", max_len=1000, default=DEFAULT_FOLDER) or DEFAULT_FOLDER
    raw = raw[2:] if raw.startswith("~/") else "." if raw == "~" else raw
    path = posixpath.normpath(raw or ".")
    if path.startswith(("/", "~")) or path == ".." or path.startswith("../"):
        raise ApiError(400, "The project folder must be inside the program's home folder")
    return path


def _mode(data: dict, default: str | None) -> str | None:
    mode = data.get("mode", default)
    if mode is not None and mode not in MODES:
        raise ApiError(400, "mode must be 'build' or 'plan'")
    return mode


def _choice(data: dict) -> dict:
    return {"provider_id": as_int(data, "provider_id", 0, 1, 2**62) if data.get("provider_id") is not None else None,
            "model": as_str(data, "model", max_len=200), "accepted": as_bool(data, "accept_unknown_context")}


async def get_overview(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    rows = ctx.db.q("SELECT * FROM code_sessions WHERE program_id=? ORDER BY updated_at DESC, id DESC LIMIT 200", (program["id"],))
    return json_response({
        "sessions": [code_store.session(r) for r in rows], "models": ctx.code.models(program), "default": ctx.code.default_choice(program),
        "min_context_tokens": MIN_CONTEXT, "default_folder": DEFAULT_FOLDER, "rules": code_store.get_rules(ctx.db, program["id"]),
        "heavy_coding": code_store.heavy(ctx.db, program["id"]),
        "coding_role": code_teams.is_coding_role(outside.template_row(ctx.db, program["id"]))})


async def put_settings(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    data = await read_json(request)
    if not isinstance(data.get("heavy_coding"), bool):
        raise ApiError(400, "heavy_coding must be true or false")
    await ctx.code.set_heavy(program, data["heavy_coding"])
    return json_response({"heavy_coding": data["heavy_coding"]})


async def post_session(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    data = await read_json(request, allow_empty=True)
    return json_response({"session": ctx.code.create(program, folder=_folder(data), mode=_mode(data, "build"), **_choice(data))}, status=201)


async def get_session(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    row = ctx.code.session(program["id"], path_int(request, "sid"))
    messages, more = ctx.code.messages(row["id"], query_int(request, "before", None, 1, 2**62), PAGE)
    return json_response({"session": code_store.session(row), "messages": messages, "more": more,
                          "changes": code_store.change_list(ctx.db, row["id"])})


async def put_session(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    data = await read_json(request)
    title = as_str(data, "title", max_len=200, required=True) if "title" in data else None
    return json_response({"session": ctx.code.update(program, path_int(request, "sid"), title=title, mode=_mode(data, None), **_choice(data))})


async def delete_session(request: web.Request) -> web.Response:
    await get_ctx(request).code.delete(require_program(request), path_int(request, "sid"))
    return json_response({"ok": True})


async def post_message(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    text = as_str(await read_json(request), "text", max_len=MAX_TEXT, required=True)
    await ctx.code.send(program, path_int(request, "sid"), text)
    return json_response({"ok": True}, status=202)


async def post_stop(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    row = ctx.code.session(program["id"], path_int(request, "sid"))
    await ctx.code.stop(program["id"], row["id"])
    ctx.audit.log("user", "code.stop", {"slug": program["slug"], "session": row["id"]})
    return json_response({"ok": True})


async def get_diff(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    row = ctx.code.session(program["id"], path_int(request, "sid"))
    change = ctx.db.one("SELECT * FROM code_changes WHERE session_id=? AND path=?", (row["id"], query_text(request, "path", 4096)))
    if change is None:
        raise ApiError(404, "This session has not changed this file")
    return json_response(code_store.change_diff(change))


async def put_rules(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    data = await read_json(request)
    try:
        rules = code_rules.clean(data.get("rules"))
    except ValueError as exc:
        raise ApiError(400, str(exc))
    if "was" in data and data["was"] != code_store.get_rules(ctx.db, program["id"]):
        raise ApiError(409, "The rules were changed somewhere else meanwhile. Open them again.", code="changed")
    code_store.set_rules(ctx.db, program, rules)
    ctx.audit.log("user", "code.rules", {"slug": program["slug"], "rules": len(rules)})
    return json_response({"rules": rules})


async def get_file(request: web.Request) -> web.Response:
    ctx, program = get_ctx(request), require_program(request)
    path = query_text(request, "path", 4096)
    if not path:
        raise ApiError(400, "path is required")
    found = await ctx.code.read_file(program["slug"], path)
    if found is None:
        raise ApiError(404, "There is no such file")
    return json_response(found)


async def put_file(request: web.Request) -> web.Response:
    """Save what the user edited. Not for the agent: its changes go through code_agent.py and the rules."""
    ctx, program = get_ctx(request), require_program(request)
    data = await read_json(request)
    path, text, version = data.get("path"), data.get("text"), data.get("version")
    if not isinstance(path, str) or not path.strip() or len(path) > 4096 or "\x00" in path:
        raise ApiError(400, "path is required")
    if not isinstance(text, str) or len(text) > MAX_SAVE or "\x00" in text:
        raise ApiError(400, "text must be a text of at most %d characters" % MAX_SAVE)
    if version is not None and not isinstance(version, str):
        raise ApiError(400, "version must be the one the file was read with, or null for a new file")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(400, "text holds characters that cannot be saved")
    return json_response(await ctx.code.save_file(program, path, text, version))


def setup_routes(app: web.Application) -> None:
    r = app.router
    base = r"/api/programs/{id:\d+}/code"
    one = base + r"/sessions/{sid:\d+}"
    r.add_get(base, get_overview)
    r.add_put(base + "/rules", put_rules)
    r.add_put(base + "/settings", put_settings)
    r.add_get(base + "/file", get_file)
    r.add_put(base + "/file", put_file)
    r.add_post(base + "/sessions", post_session)
    r.add_get(one, get_session)
    r.add_put(one, put_session)
    r.add_delete(one, delete_session)
    r.add_post(one + "/messages", post_message)
    r.add_post(one + "/stop", post_stop)
    r.add_get(one + "/diff", get_diff)
