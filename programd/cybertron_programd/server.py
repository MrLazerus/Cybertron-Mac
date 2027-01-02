"""aiohttp application served on the program's unix socket (SPEC section 3)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import secrets
import stat
from pathlib import Path

from aiohttp import web

from cybertron_common import images as imagelib
from cybertron_common.clipboard import MAX_TEXT_BYTES, ClipboardTextError, check_text_bytes

from .clipboard import Clipboard, ClipboardError
from .code import CodeTools
from .config import Config
from .files import PathOutsideHome, confine_to_home, list_entries
from .mcp import McpBadRequest, McpGone, McpLimit, McpSupervisor
from .result import ToolError
from .tools import ToolRunner

log = logging.getLogger("programd.server")

UPLOAD_MAX_BYTES = 200 * 1024 * 1024
RUNNER_KEY: web.AppKey = web.AppKey("runner", ToolRunner)
CONFIG_KEY: web.AppKey = web.AppKey("config", Config)
MCP_KEY: web.AppKey = web.AppKey("mcp", McpSupervisor)
CLIPBOARD_KEY: web.AppKey = web.AppKey("clipboard", Clipboard)
CODE_KEY: web.AppKey = web.AppKey("code", CodeTools)


def _err(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _json_body(request: web.Request) -> dict:
    try:
        data = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        raise web.HTTPBadRequest(text=json.dumps({"error": "body must be JSON"}),
                                 content_type="application/json") from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "body must be a JSON object"}),
                                 content_type="application/json")
    return data


async def handle_health(request: web.Request) -> web.Response:
    cfg: Config = request.app[CONFIG_KEY]
    runner: ToolRunner = request.app[RUNNER_KEY]
    browser = runner.browser
    body = {
        "ok": True, "slug": cfg.slug, "display": cfg.display,
        "browser": await browser.status(),
        # "on" | "off" | "unknown" (no browser has been seen yet). "off" means the browser
        # runs with --no-sandbox, which only happens with the operator's opt-in file.
        "browser_sandbox": await asyncio.to_thread(browser.sandbox_status),
    }
    if browser.problem:
        body["browser_error"] = browser.problem    # e.g. sandbox cannot start, CDP port squatted
    return web.json_response(body)


async def handle_tool(request: web.Request) -> web.Response:
    runner: ToolRunner = request.app[RUNNER_KEY]
    body = await _json_body(request)
    name = body.get("name")
    call_id = str(body.get("call_id") or secrets.token_hex(8))
    if not isinstance(name, str) or not name:
        return web.json_response({"ok": False, "text": "tool name is required", "images": [], "meta": {}})
    args = body.get("args")
    if isinstance(args, str):                     # tolerate JSON-encoded argument strings
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            return web.json_response({"ok": False, "text": "args is not valid JSON", "images": [], "meta": {}})
    # Run detached from the request so a dropped connection cannot leave a tool half-done
    # without its cleanup. /v1/cancel stops a shell call or a screen tool; the tool task then
    # still returns an ordinary (ok:false, cancelled) result, which is what is sent back.
    task = asyncio.ensure_future(runner.run(call_id, name, args))
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        await runner.cancel(call_id)        # the request itself is going away (or shutdown)
        raise
    return web.json_response(result.to_wire())


async def handle_cancel(request: web.Request) -> web.Response:
    runner: ToolRunner = request.app[RUNNER_KEY]
    body = await _json_body(request)
    call_id = str(body.get("call_id") or "")
    cancelled = (await runner.cancel(call_id) or await request.app[CODE_KEY].cancel(call_id)) if call_id else False
    return web.json_response({"ok": True, "cancelled": cancelled})


async def handle_code(request: web.Request) -> web.Response:
    """One step of the coding agent (code.py). Detached from the request like a tool call."""
    code: CodeTools = request.app[CODE_KEY]
    body = await _json_body(request)
    call_id = str(body.get("call_id") or secrets.token_hex(8))
    task = asyncio.ensure_future(code.run(call_id, body.get("op"), body.get("args")))
    try:
        return web.json_response(await asyncio.shield(task))
    except asyncio.CancelledError:
        await code.cancel(call_id)
        raise


async def handle_screenshot(request: web.Request) -> web.Response:
    runner: ToolRunner = request.app[RUNNER_KEY]
    fmt = (request.query.get("format") or "jpeg").lower()
    if fmt not in ("jpeg", "jpg", "png"):
        return _err(400, "format must be jpeg or png")
    try:
        max_width = int(request.query.get("max_width") or 640)
    except ValueError:
        return _err(400, "max_width must be a number")
    max_width = max(64, min(max_width, 4096))
    try:
        data, mime = await runner.desktop.capture(max_width=max_width, fmt=fmt)
    except ToolError as exc:
        return _err(503, str(exc))
    return web.Response(body=data, content_type=mime, headers={"Cache-Control": "no-store"})


def _resolve(request: web.Request, default: Path | None = None) -> Path:
    cfg: Config = request.app[CONFIG_KEY]
    try:
        return confine_to_home(cfg.home, request.query.get("path"), default)
    except PathOutsideHome as exc:
        raise web.HTTPForbidden(text=json.dumps({"error": str(exc)}),
                                content_type="application/json") from None


def _display_path(cfg: Config, path: Path) -> str:
    return str(path)


async def handle_files(request: web.Request) -> web.Response:
    cfg: Config = request.app[CONFIG_KEY]
    path = _resolve(request)
    if not path.exists():
        return _err(404, "no such directory")
    if not path.is_dir():
        return _err(400, "not a directory")
    try:
        entries = await asyncio.to_thread(list_entries, path)
    except OSError as exc:
        return _err(403, f"cannot list: {exc.strerror or exc}")
    return web.json_response({"path": _display_path(cfg, path), "home": os.path.realpath(cfg.home),
                              "entries": entries})


MAX_RESOLVE = 200


def _where(home: Path, cwd: Path, raw: str) -> dict:
    """location: the entry itself, with every link on the way to it followed. real: where it leads to. Nothing is changed."""
    path = home / raw[2:] if raw == "~" or raw.startswith("~/") else Path(raw)
    text = str(path if path.is_absolute() else cwd / path)
    last = text.rstrip("/").rpartition("/")[2]
    real = os.path.realpath(text)
    location = real if last in ("", ".", "..") else os.path.join(os.path.realpath(os.path.dirname(text.rstrip("/"))), last)
    return {"location": location, "real": real, "exists": os.path.lexists(text)}


async def handle_paths(request: web.Request) -> web.Response:
    """Where paths lead, for the rules of the user: the control server cannot look into this home itself."""
    cfg: Config = request.app[CONFIG_KEY]
    paths = (await _json_body(request)).get("paths")
    if not isinstance(paths, list) or len(paths) > MAX_RESOLVE or any(
            not isinstance(p, str) or not p or len(p) > 4096 or "\x00" in p for p in paths):
        return _err(400, "paths must be a list of at most %d paths" % MAX_RESOLVE)
    cwd = request.app[RUNNER_KEY].shell.cwd
    if not cwd.is_dir():
        cwd = cfg.home              # the next command falls back to it in the same way (ShellRunner.resolve_cwd)
    found = await asyncio.to_thread(lambda: [_where(cfg.home, cwd, p) for p in paths])
    return web.json_response({"home": os.path.realpath(cfg.home), "cwd": str(cwd), "paths": found})


async def handle_file_get(request: web.Request) -> web.StreamResponse:
    path = _resolve(request)
    if request.query.get("path") in (None, ""):
        return _err(400, "path is required")
    try:
        st = path.stat()
    except OSError:
        return _err(404, "no such file")
    if not stat.S_ISREG(st.st_mode):
        return _err(400, "not a regular file")
    if not os.access(path, os.R_OK):
        return _err(403, "file is not readable")
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    safe_name = path.name.replace('"', "").replace("\r", "").replace("\n", "")
    ascii_name = safe_name.encode("ascii", "replace").decode("ascii")
    return web.FileResponse(path, headers={
        "Content-Type": mime,
        "Content-Disposition": f'attachment; filename="{ascii_name}"',
        "Cache-Control": "no-store",
    })


async def handle_file_put(request: web.Request) -> web.Response:
    cfg: Config = request.app[CONFIG_KEY]
    raw = request.query.get("path")
    if raw in (None, ""):
        return _err(400, "path is required (a file name lands in ~/.cybertron/inbox)")
    assert raw is not None
    # A bare file name (no directory part) goes to the inbox; anything else is home-relative.
    if "/" not in raw and raw not in (".", "..", "~"):
        cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
        candidate = str(cfg.inbox_dir / raw)
    else:
        candidate = raw
    try:
        path = confine_to_home(cfg.home, candidate)
    except PathOutsideHome as exc:
        return _err(403, str(exc))
    if path.is_dir():
        return _err(400, "path is a directory")
    if request.content_length is not None and request.content_length > UPLOAD_MAX_BYTES:
        return _err(413, "file too large (limit 200 MB)")
    tmp = path.with_name(f".{path.name}.upload-{secrets.token_hex(4)}")
    total = 0
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # re-check after mkdir: a symlinked parent must not lead outside the home
        confine_to_home(cfg.home, str(path.parent))
        with open(tmp, "wb") as fh:
            async for chunk in request.content.iter_chunked(256 * 1024):
                total += len(chunk)
                if total > UPLOAD_MAX_BYTES:
                    raise ValueError("too large")
                fh.write(chunk)
        os.replace(tmp, path)
    except ValueError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return _err(413, "file too large (limit 200 MB)")
    except PathOutsideHome as exc:
        return _err(403, str(exc))
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return _err(403, f"cannot write: {exc.strerror or exc}")
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return web.json_response({"ok": True, "path": str(path), "size": total})


async def handle_clipboard(request: web.Request) -> web.Response:
    """Raw body: text/plain (UTF-8) or a picture, which is judged by its bytes. Read from the
    stream under its own cap, which the app's client_max_size does not touch."""
    board: Clipboard = request.app[CLIPBOARD_KEY]
    is_text = request.content_type == "text/plain"
    if not is_text and not request.content_type.startswith("image/"):
        return _err(415, "the clipboard takes text/plain or an image")
    limit = MAX_TEXT_BYTES if is_text else imagelib.MAX_IMAGE_BYTES
    data = bytearray()
    async for chunk in request.content.iter_chunked(256 * 1024):
        data += chunk
        if len(data) > limit:
            return _err(413, "too large for the clipboard (limit %s)" % imagelib.human_size(limit))
    body = bytes(data)
    saved = None
    try:
        if is_text:
            await board.set(check_text_bytes(body))
        else:
            info = imagelib.inspect(body)
            await board.set(body, info.mime)
            try:
                saved = str(board.save(body, info))
            except (OSError, PathOutsideHome) as exc:       # the clipboard is set all the same
                log.warning("pasted image not saved to the inbox: %s", exc)
    except (ClipboardTextError, imagelib.ImageError) as exc:
        return _err(400, str(exc))
    except ClipboardError as exc:
        return _err(exc.status, str(exc))
    return web.json_response({"ok": True, "size": len(body), "saved_path": saved})


# -- stdio MCP servers (mcp.py): programd starts them and shuttles JSON-RPC lines, nothing more ------
async def handle_mcp_start(request: web.Request) -> web.Response:
    sup: McpSupervisor = request.app[MCP_KEY]
    try:
        return web.json_response(await sup.start(await _json_body(request)))
    except McpBadRequest as exc:
        return _err(400, str(exc))
    except McpLimit as exc:
        return _err(409, str(exc))


async def handle_mcp_request(request: web.Request) -> web.Response:
    sup: McpSupervisor = request.app[MCP_KEY]
    try:
        return web.json_response(await sup.request(await _json_body(request)))
    except McpBadRequest as exc:
        return _err(400, str(exc))
    except McpGone as exc:
        # Not an HTTP error: the caller needs to know whether its message was delivered.
        return web.json_response({"ok": False, "dead": True, "delivered": exc.delivered, "error": str(exc),
                                  "stderr": exc.stderr, "exit_code": exc.exit_code})


async def handle_mcp_stop(request: web.Request) -> web.Response:
    sup: McpSupervisor = request.app[MCP_KEY]
    body = await _json_body(request)
    sid = body.get("id")
    if sid is not None and not isinstance(sid, str):
        return _err(400, "id must be a string")
    return web.json_response({"ok": True, "stopped": await sup.stop(sid)})


async def handle_mcp_status(request: web.Request) -> web.Response:
    return web.json_response(request.app[MCP_KEY].status())


SLUG_HEADER = "X-Cybertron-Slug"


@web.middleware
async def error_middleware(request: web.Request, handler):
    # The control server names the program it believes it is talking to. If this daemon was reached
    # through another program's socket path (a swapped symlink), refuse before doing anything: the
    # request, with its arguments or upload, was meant for somebody else. The server checks the
    # listener's uid as well (peercred.py); this is the second lock on the same door.
    wanted = request.headers.get(SLUG_HEADER)
    if wanted is not None and wanted != request.app[CONFIG_KEY].slug:
        log.error("SECURITY: refused %s %s addressed to program %r (this is %r)", request.method, request.path,
                  wanted[:64], request.app[CONFIG_KEY].slug)
        return _err(421, "this tool daemon belongs to another program")
    try:
        return await handler(request)
    except web.HTTPException as exc:
        if exc.content_type == "application/json" or exc.status < 400:
            raise
        return _err(exc.status, exc.reason or "error")
    except asyncio.CancelledError:
        raise
    except Exception as exc:                                       # noqa: BLE001
        log.exception("unhandled error in %s %s", request.method, request.path)
        if request.path == "/v1/tool":
            return web.json_response({"ok": False, "text": f"Internal programd error: {type(exc).__name__}: {exc}",
                                      "images": [], "meta": {}})
        return _err(500, f"internal error: {type(exc).__name__}")


def create_app(cfg: Config) -> web.Application:
    app = web.Application(middlewares=[error_middleware], client_max_size=64 * 1024 * 1024)
    cfg.ensure_dirs()
    app[CONFIG_KEY] = cfg
    app[RUNNER_KEY] = ToolRunner(cfg)
    app[MCP_KEY] = McpSupervisor(cfg)
    app[CLIPBOARD_KEY] = Clipboard(cfg)
    app[CODE_KEY] = CodeTools(cfg)
    app.router.add_post("/v1/code", handle_code)
    app.router.add_get("/v1/health", handle_health)
    app.router.add_post("/v1/tool", handle_tool)
    app.router.add_post("/v1/cancel", handle_cancel)
    app.router.add_get("/v1/screenshot", handle_screenshot)
    app.router.add_get("/v1/files", handle_files)
    app.router.add_post("/v1/paths", handle_paths)
    app.router.add_get("/v1/file", handle_file_get)
    app.router.add_put("/v1/file", handle_file_put)
    app.router.add_post("/v1/clipboard", handle_clipboard)
    app.router.add_post("/v1/mcp/start", handle_mcp_start)
    app.router.add_post("/v1/mcp/request", handle_mcp_request)
    app.router.add_post("/v1/mcp/stop", handle_mcp_stop)
    app.router.add_get("/v1/mcp/status", handle_mcp_status)

    async def _cleanup(app_: web.Application) -> None:
        await app_[MCP_KEY].close()
        await app_[RUNNER_KEY].close()
        await app_[CODE_KEY].close()

    app.on_cleanup.append(_cleanup)
    return app


async def serve(cfg: Config, stop: asyncio.Event | None = None) -> None:
    """Run the daemon until `stop` is set (or forever)."""
    app = create_app(cfg)
    sock = cfg.socket_path
    sock.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        if sock.is_socket() or sock.exists():
            sock.unlink()
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=5.0)
    await runner.setup()
    site = web.UnixSite(runner, str(sock))
    await site.start()
    # 0660: the program and the cybertron group (the run dir is setgid cybertron) may connect
    with contextlib.suppress(OSError):
        os.chmod(sock, 0o660)
    log.info("programd for %s listening on %s (display %s, cdp port %s)",
             cfg.slug, sock, cfg.display or "none", cfg.cdp_port)
    try:
        await (stop or asyncio.Event()).wait()
    finally:
        # stop running commands first so in-flight /v1/tool requests can answer and close
        with contextlib.suppress(Exception):
            await app[RUNNER_KEY].shell.close()
            await app[CODE_KEY].close()
        # MCP servers first of all release whoever waits in /v1/mcp/request
        with contextlib.suppress(Exception):
            await app[MCP_KEY].close()
        await runner.cleanup()
        with contextlib.suppress(OSError):
            sock.unlink()
