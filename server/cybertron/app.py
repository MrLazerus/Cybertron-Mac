"""Application assembly: context, middlewares, static files, lifecycle (SPEC 4, 4.6)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import warnings
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

from . import (
    access, api_programs, api_brain, api_code, api_core, api_gpu, api_providers, api_resources, api_speech, api_storage,
    api_teams, api_templates, api_update, auth, hostcheck, hostinfo, secret_guard, secrets_keeper, vnc,
)
from .admin import Admin
from .api_util import ApiError, error_response, maintenance
from .audit import Audit
from .programd_client import ProgramdClient
from .programs import ProgramService
from .brain import BrainStore
from .brain_review import BrainReviewer
from .code_agent import CodeService
from .db import Database
from .events import EventBus
from .gpu import Gpu
from .gridctl import Gridctl, fake_mode
from .mcp import McpManager
from .storage import Storage
from .team_messages import TeamMessages
from .team_templates import TemplateService
from .teams import TeamService

log = logging.getLogger("cybertron.app")

try:
    from cybertron_common import paths as _paths

    _DATA_DIR = Path(_paths.DATA_DIR)
    _NOVNC_DIR = Path(_paths.NOVNC_DIR)
    _SETUP_TOKEN_FILE = Path(_paths.SETUP_TOKEN_FILE)
    _DB_NAME = _paths.DB_NAME
    _UPDATE_STATUS_FILE = Path(_paths.UPDATE_STATUS_FILE)
    _SECRETS_RUN_DIR = Path(_paths.SECRETS_RUN_DIR)
except Exception:  # pragma: no cover
    _DATA_DIR = Path("/var/lib/cybertron")
    _NOVNC_DIR = Path("/usr/share/novnc")
    _SETUP_TOKEN_FILE = Path("/etc/cybertron/setup-token")
    _DB_NAME = "grid.db"
    _UPDATE_STATUS_FILE = Path("/var/lib/cybertron-update/status.json")
    _SECRETS_RUN_DIR = Path("/run/cybertron-secrets")

MAX_JSON_BODY = 4 * 1024 * 1024

# connect-src 'self' covers the same-origin VNC WebSocket (CSP3: 'self' matches ws/wss on the same
# host and port). Bare ws:/wss: scheme sources would allow sockets to any host, i.e. exfiltration.
CSP = (
    "default-src 'self'; img-src 'self' data: blob:; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
    ".mp3": "audio/mpeg",
    ".oga": "audio/ogg",
}


class Ctx:
    """Shared services; ``app["ctx"]``. See SPEC 4.6."""

    db: Database
    events: EventBus
    brain: BrainStore
    programd: ProgramdClient
    gridctl: Gridctl
    programs: ProgramService
    review: BrainReviewer
    mcp: McpManager                 # MCP sessions and tool cache (mcp.py)
    teams: TeamService              # units, rules and who may send what to whom (teams.py)
    team_messages: TeamMessages     # the messages between programs: storing, delivering, stopping (team_messages.py)
    gpu: Gpu                        # training on the GPU of this computer (gpu.py)
    code: CodeService               # the coding agent of the Code tab (code_agent.py)
    templates: TemplateService      # ready-made teams (team_templates.py)
    runtime: Any
    audit: Audit
    data_dir: Path
    # foundation-internal
    auth: auth.Auth
    vnc: vnc.VncHub
    fake: bool
    host_policy: hostcheck.HostPolicy
    access: access.AccessPolicy
    web_dir: Path
    novnc_dir: Path
    hostinfo: hostinfo.HostInfo      # GET /api/host (hostinfo.py)
    storage: Storage                 # sizes, cleaning up, giving empty space back (storage.py)
    updates: api_update.Updates      # upgrades from the web: hold, freeze, /api/update (api_update.py)
    secrets: secrets_keeper.Keeper   # the key of the stored secrets (secrets_keeper.py; the values: db.vault)
    guard: secret_guard.Guard        # takes the values of secrets out of texts (secret_guard.py)
    admin: Admin                     # flight recorder, snapshots, rules and the rest of SPEC section 13 (admin/)

    def __init__(self) -> None:
        self.runtime = None
        self.closing = False
        self.auth_lock = asyncio.Lock()
        self.env_dirty: set[int] = set()     # replaced by a db-backed set in create_app (api_resources.py)
        self.env_writing: dict = {}         # env files that are being written now (api_resources.EnvChange)


# -- middlewares -----------------------------------------------------------------------------
@web.middleware
async def error_middleware(request: web.Request, handler):
    is_api = request.path.startswith("/api/")
    try:
        return await handler(request)
    except ApiError as exc:
        return error_response(exc.status, request.app["ctx"].guard.text(exc.message), exc.headers, exc.code)
    except web.HTTPException as exc:
        if is_api and exc.status >= 400:
            message = {404: "Not found", 405: "Method not allowed", 413: "Request body too large"}.get(
                exc.status, exc.reason or "Error"
            )
            headers = {"Allow": exc.headers["Allow"]} if "Allow" in exc.headers else None
            return error_response(exc.status, message, headers)
        raise
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("unhandled error in %s %s", request.method, request.path)
        if is_api:
            return error_response(500, "Internal server error")
        return web.Response(status=500, text="Internal server error")


def _leave_no_body(request: web.Request, response: web.StreamResponse) -> None:
    """A request that is answered before its body was read (an upload that is too large, for example) must
    not block the next one on the same connection. aiohttp stops reading from a connection while more than
    128 KB wait in it, and when all of the body has arrived it does not throw it away: the next request was
    then never read, and ended after 75 seconds with a reset connection."""
    if not request.can_read_body or isinstance(response, web.WebSocketResponse):
        return
    if request.content.is_eof() and request.content.exception() is None:
        request.content.read_nowait()       # everything is here: drop it, which also starts reading again
    else:
        response.force_close()              # still arriving: aiohttp reads on for a while, then closes
        response.headers["Connection"] = "close"    # the headers were made before this is called


async def _on_prepare(request: web.Request, response: web.StreamResponse) -> None:
    _leave_no_body(request, response)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")


# -- static files ------------------------------------------------------------------------------
def safe_join(root: Path, rel: str) -> Path | None:
    """Resolve ``rel`` under ``root``; None if it is unsafe, hidden or escapes the root."""
    if "\x00" in rel or "\\" in rel:
        return None
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." or p.startswith(".") for p in parts):
        return None
    try:
        root_real = root.resolve()
        target = root_real.joinpath(*parts).resolve()
        target.relative_to(root_real)
    except (OSError, ValueError, RuntimeError):
        return None
    return target


def _file_response(path: Path, cache: str) -> web.StreamResponse:
    headers = {"Cache-Control": cache}
    ctype = CONTENT_TYPES.get(path.suffix.lower())
    if ctype:
        headers["Content-Type"] = ctype
    return web.FileResponse(path, headers=headers)


def _serve(root: Path, rel: str, cache: str) -> web.StreamResponse:
    target = safe_join(root, rel)
    if target is None or not target.is_file():
        raise web.HTTPNotFound()
    return _file_response(target, cache)


async def index_handler(request: web.Request) -> web.StreamResponse:
    ctx: Ctx = request.app["ctx"]
    # Without a login ("none" mode) this is always the app. With one: a navigation cannot carry
    # the session-key header, so the app shell (which holds no secrets) is served on the cookie
    # alone; every /api call still needs the full session.
    page = "index.html" if ctx.auth.has_session(request) else "login.html"
    target = safe_join(ctx.web_dir, page)
    if target is None or not target.is_file():
        return web.Response(
            status=503, content_type="text/plain",
            text=f"CYBERTRON is running, but the web UI was not found ({page} missing in {ctx.web_dir}).\n",
        )
    return _file_response(target, "no-store")


async def novnc_handler(request: web.Request) -> web.StreamResponse:
    ctx: Ctx = request.app["ctx"]
    return _serve(ctx.novnc_dir, request.match_info["path"], "public, max-age=3600")


async def static_handler(request: web.Request) -> web.StreamResponse:
    ctx: Ctx = request.app["ctx"]
    rel = request.match_info["path"]
    if rel == "api" or rel.startswith("api/"):
        raise web.HTTPNotFound()
    if rel == "index.html":
        return await index_handler(request)
    return _serve(ctx.web_dir, rel, "no-cache")


# -- lifecycle ---------------------------------------------------------------------------------
def _default_runtime_factory(ctx: Ctx):
    from .runtime import Runtime  # the agent-loop half of the server (SPEC 4.6)

    return Runtime(ctx)


async def _on_startup(app: web.Application) -> None:
    ctx: Ctx = app["ctx"]
    ctx.events.bind_loop(asyncio.get_running_loop())
    ctx.unguard_logs = secret_guard.guard_logs(ctx.guard)
    ctx.updates.start()         # first: in the middle of an upgrade no work may start
    try:
        ctx.team_messages.prepare()     # before anything runs: paused units, and what was going on when the server ended
    except Exception:
        log.exception("messages between programs could not be put in order; until they are, none are sent or delivered")
        ctx.team_messages.in_order = False
    await ctx.runtime.start()
    ctx.code.start()
    ctx.programs.start()
    ctx.team_messages.start()
    ctx.templates.start()           # removes a team that was only half made when the server ended
    ctx.storage.start()
    await ctx.gpu.start()
    ctx.secrets.start()
    await ctx.admin.start()
    ctx.audit.log("system", "server.start", {"fake": ctx.fake})
    if ctx.env_dirty:
        # Env files that could not be written before the restart (kept in the database).
        ctx.env_retry = asyncio.get_running_loop().create_task(_retry_env(ctx))
    if not ctx.auth.enabled:
        log.info("no login (%s=none): the UI is reachable from %s", access.AUTH_ENV, ctx.access.describe())
    elif ctx.auth.setup_required:
        # Make sure a setup token exists (generated under the data dir when none was provisioned).
        if ctx.auth.setup_token() is None:
            log.error("no setup token is available; the admin password cannot be set")
        else:
            log.info("first run: open the UI and enter the setup token to choose the admin password")
    log.info("accepted Host names: %s", ctx.host_policy.describe())
    log.info("CYBERTRON ready (data: %s, web: %s%s)", ctx.data_dir, ctx.web_dir, ", SIMULATION" if ctx.fake else "")


async def _retry_env(ctx: Ctx) -> None:
    try:
        while ctx.updates.frozen() or maintenance(ctx):     # gridctl would refuse until the upgrade has finished
            await asyncio.sleep(api_update.LOOK_SECONDS)
        await api_resources.retry_dirty_env(ctx)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("retrying env files failed")


async def _on_shutdown(app: web.Application) -> None:
    # Long-lived responses (SSE, VNC) must end before the server can drain connections.
    ctx: Ctx = app["ctx"]
    ctx.closing = True
    ctx.events.close()
    await ctx.vnc.close_all()


async def _on_cleanup(app: web.Application) -> None:
    ctx: Ctx = app["ctx"]
    await ctx.updates.close()       # first: runs that end now must not look like the idle grid an upgrade waits for
    await ctx.secrets.close()
    try:
        await ctx.storage.close()   # its connections to the database end before the one of the server
    except Exception:
        log.exception("storage.close() failed")
    try:
        await ctx.templates.close()     # before the programs: it may be making one
    except Exception:
        log.exception("templates.close() failed")
    retry = getattr(ctx, "env_retry", None)
    if retry is not None and not retry.done():
        retry.cancel()
        with contextlib.suppress(BaseException):
            await retry
    try:
        await ctx.review.close()
    except Exception:
        log.exception("review.close() failed")
    await ctx.admin.close()         # before the runtime: nothing may start a run while the others end
    for closer in (ctx.team_messages.close, ctx.code.close, ctx.runtime.close):     # no message may start a run while the others end
        try:
            await closer()
        except Exception:
            log.exception("%s.close() failed", type(closer.__self__).__name__.lower())
    for closer in (ctx.gpu.close, ctx.mcp.close, ctx.programs.close, ctx.programd.close):
        try:
            await closer()
        except Exception:
            log.exception("shutdown step failed")
    ctx.auth.close()
    ctx.db.close()
    getattr(ctx, "unguard_logs", lambda: None)()


def refuse_while_restoring(status_file: Path) -> None:
    """A rollback puts the old code back first, then moves the database away, and then the one from
    before the upgrade takes its place (vm/cybertron-update, SPEC section 12). Started in between, this
    would use the newer database, or SQLite would make an empty one and the grid would look as if
    everything was gone. systemd starts the server again every 2 seconds."""
    try:
        status = json.loads(status_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(status, dict) and status.get("database") == "restoring":
        raise RuntimeError("the database is being put back after a failed upgrade. If this does not end, see: "
                           "journalctl -u cybertron-update -u cybertron-update-boot -u cybertron-update-recover")


def create_app(
    *,
    data_dir: str | os.PathLike | None = None,
    web_dir: str | os.PathLike | None = None,
    novnc_dir: str | os.PathLike | None = None,
    fake: bool | None = None,
    runtime_factory: Callable[[Ctx], Any] | None = None,
    setup_token_file: str | os.PathLike | None = None,
    allowed_hosts: str | None = None,
    auth_mode: str | None = None,
    bind: str | None = None,
    allow_from: str | None = None,
) -> web.Application:
    """Build the control server. ``runtime_factory(ctx)`` lets tests inject a fake Runtime.
    ``allowed_hosts`` overrides ``CYBERTRON_ALLOWED_HOSTS`` (extra Host names, see hostcheck.py).
    ``auth_mode`` ("none" | "password") overrides ``CYBERTRON_AUTH``; ``bind`` is the address the
    caller is going to listen on and ``allow_from`` overrides ``CYBERTRON_ALLOW_FROM`` (access.py)."""
    env = os.environ
    mode = access.parse_mode(env.get(access.AUTH_ENV) if auth_mode is None else auth_mode)
    is_fake = fake_mode() if fake is None else bool(fake)

    ctx = Ctx()
    ctx.fake = is_fake
    ctx.data_dir = Path(data_dir or env.get("CYBERTRON_DATA") or _DATA_DIR)
    ctx.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(ctx.data_dir, 0o750)
    except OSError:
        pass
    ctx.web_dir = Path(web_dir or env.get("CYBERTRON_WEB") or Path(__file__).resolve().parents[2] / "web")
    ctx.novnc_dir = Path(novnc_dir or env.get("CYBERTRON_NOVNC") or _NOVNC_DIR)

    refuse_while_restoring(_UPDATE_STATUS_FILE)
    ctx.db = Database(ctx.data_dir / _DB_NAME)
    ctx.db.vault.keys = secrets_keeper.key_folder(is_fake, ctx.data_dir, _SECRETS_RUN_DIR)
    ctx.db.vault.unlock(may_change_store=False)         # encrypts what is not encrypted yet; the rest: secrets_keeper.py
    # Programs whose env file write failed (api_resources.py): kept in the database, so a failed
    # write (e.g. one removing a revoked shared secret) is retried after a restart too.
    ctx.env_dirty = ctx.db.id_set("env_dirty")
    ctx.events = EventBus()
    ctx.audit = Audit(ctx.db)
    ctx.guard = secret_guard.Guard(ctx.db)
    ctx.audit.hide = ctx.guard.value
    ctx.guard.of(None)
    ctx.brain = BrainStore(ctx.db, ctx.data_dir, ctx.events)
    ctx.gridctl = Gridctl(fake=is_fake)
    ctx.programd = ProgramdClient(fake=is_fake)
    if is_fake:
        fake_grid = ctx.gridctl.backend
        ctx.programd.backend.desktop_up = lambda slug: fake_grid.programs.get(slug, {}).get("desktop", "active") == "active"
        fake_grid.disk = ctx.programd.backend
    # In fake mode the provisioned file is only used when CYBERTRON_ETC points at a dev tree
    # (`make run-fake` pre-creates the token there); otherwise one is generated under the data dir.
    # No setup token is read or generated without a login.
    token_file = (setup_token_file or env.get("CYBERTRON_SETUP_TOKEN_FILE")
                  or (_SETUP_TOKEN_FILE if (not is_fake or env.get("CYBERTRON_ETC")) else None))
    ctx.auth = auth.Auth(ctx.db, ctx.data_dir,
                         Path(token_file) if (token_file and mode == "password") else None, mode=mode)
    ctx.access = access.AccessPolicy(
        mode,
        bind or env.get(access.BIND_ENV) or access.DEFAULT_BIND,
        env.get(access.ALLOW_ENV, "") if allow_from is None else allow_from,
    )
    ctx.vnc = vnc.VncHub(fake=is_fake)
    ctx.programs = ProgramService(ctx)
    ctx.review = BrainReviewer(ctx)
    ctx.mcp = McpManager(ctx)
    ctx.team_messages = TeamMessages(ctx)
    ctx.teams = TeamService(ctx)
    ctx.templates = TemplateService(ctx)
    ctx.hostinfo = hostinfo.HostInfo(ctx.data_dir)
    ctx.storage = Storage(ctx)
    ctx.updates = api_update.Updates(ctx)
    ctx.gridctl.frozen = ctx.updates.frozen
    ctx.secrets = secrets_keeper.Keeper(ctx)
    ctx.admin = Admin(ctx)

    def _peer_mismatch(info: dict) -> None:
        # Somebody other than the program's own user listens on its socket: a compromise signal.
        ctx.audit.log("system", "security.socket_peer_mismatch", info)

    ctx.programd.verifier.on_mismatch = _peer_mismatch
    ctx.vnc.verifier.on_mismatch = _peer_mismatch
    ctx.host_policy = hostcheck.HostPolicy(
        env.get(hostcheck.ENV_VAR, "") if allowed_hosts is None else allowed_hosts
    )
    ctx.gpu = Gpu(ctx)
    ctx.code = CodeService(ctx)
    ctx.runtime = (runtime_factory or _default_runtime_factory)(ctx)

    app = web.Application(
        # Host validation runs first and on every path (static files and the WebSocket too).
        middlewares=[access.make_middleware(ctx.access), hostcheck.make_middleware(ctx.host_policy),
                     error_middleware, auth.auth_middleware],
        client_max_size=MAX_JSON_BODY,
    )
    with warnings.catch_warnings():
        # SPEC 4.6 fixes the context key as the plain string "ctx"; aiohttp prefers AppKey.
        warnings.simplefilter("ignore")
        app["ctx"] = ctx
    app.on_response_prepare.append(_on_prepare)
    app.on_startup.append(_on_startup)
    app.on_shutdown.append(_on_shutdown)
    app.on_cleanup.append(_on_cleanup)

    auth.setup_routes(app)
    api_core.setup_routes(app)
    api_providers.setup_routes(app)
    api_programs.setup_routes(app)
    api_brain.setup_routes(app)
    api_resources.setup_routes(app)
    api_speech.setup_routes(app)
    api_storage.setup_routes(app)
    api_teams.setup_routes(app)
    api_code.setup_routes(app)
    api_templates.setup_routes(app)
    api_update.setup_routes(app)
    api_gpu.setup_routes(app)
    ctx.admin.setup_routes(app)
    secrets_keeper.setup_routes(app)
    vnc.setup_routes(app)

    app.router.add_get("/", index_handler)
    app.router.add_get("/novnc/{path:.+}", novnc_handler)
    app.router.add_get("/{path:.+}", static_handler)
    return app
