"""Authenticated WebSocket <-> unix socket byte proxy for the live desktop (SPEC 4.3 /vnc).

The browser's noVNC client speaks RFB inside binary WebSocket frames; Xtigervnc listens on
``/run/cybertron/<slug>/vnc.sock`` with no authentication of its own. This proxy is therefore the
only door to a desktop: the auth middleware checks the session where there is a login (cookie
plus session key or a one-time ticket, see auth.py) and this handler insists on an Origin header
that names our own Host, in every auth mode (browsers do not apply CORS to WebSockets, and
always send Origin on them). Without a login that Origin check is what keeps other web pages out.

The socket lives in a directory the program owns, so before any byte is relayed the listener is
authenticated by uid (peercred.py): a program that swaps its ``vnc.sock`` for a link to another
program's socket gets a 503, not the other desktop.

Bytes are relayed unmodified in both directions. Backpressure: socket->browser waits on the
WebSocket's drain, browser->socket waits on the stream writer's drain, so a slow side slows the
other instead of buffering without bound.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from aiohttp import WSMsgType, web

from .api_util import ApiError, get_ctx, require_program
from .auth import origin_ok
from .peercred import PeerCredError, PeerVerifier

log = logging.getLogger("cybertron.vnc")

try:
    from cybertron_common import paths as _paths

    def vnc_socket_path(slug: str) -> str:
        return str(_paths.vnc_socket(slug))
except Exception:  # pragma: no cover
    def vnc_socket_path(slug: str) -> str:
        return f"/run/cybertron/{slug}/vnc.sock"

READ_CHUNK = 64 * 1024
MAX_WS_MESSAGE = 4 * 1024 * 1024      # clipboard pastes are the largest client messages
CONNECT_TIMEOUT = 5.0
MAX_VIEWERS_PER_PROGRAM = 8
# "Take control" is held by a person looking at the desktop. When the last viewer of a desktop
# is gone (tab closed, browser crashed, network lost, session expired) and nobody comes back
# within this many seconds, control returns to the program; otherwise its screen tools would stay
# blocked until somebody noticed.
CONTROL_GRACE = 45.0


class VncHub:
    """Tracks open viewer sockets so they can be closed on program deletion and shutdown."""

    def __init__(self, fake: bool = False, socket_path=vnc_socket_path, peer_uid=None):
        """``peer_uid(slug) -> uid`` overrides which uid must be listening on a program's vnc.sock
        (default: the Linux user ``program-<slug>``, which runs Xtigervnc); for tests."""
        self.fake = fake
        self.socket_path = socket_path
        self.verifier = PeerVerifier(peer_uid, enabled=not fake)
        self._sessions: dict[int, set[web.WebSocketResponse]] = {}
        self.control_grace = CONTROL_GRACE
        self._release: dict[int, asyncio.Task] = {}

    # -- handing control back when nobody is watching -------------------------------------------
    def _disarm(self, program_id: int) -> None:
        task = self._release.pop(program_id, None)
        if task is not None and task is not _current_task():
            task.cancel()

    def _arm(self, ctx, program_id: int, slug: str) -> None:
        self._disarm(program_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._release_later(ctx, program_id, slug))
        self._release[program_id] = task
        task.add_done_callback(lambda t, b=program_id: self._release.pop(b, None) if self._release.get(b) is t else None)

    async def _release_later(self, ctx, program_id: int, slug: str) -> None:
        await asyncio.sleep(self.control_grace)
        if self.count(program_id) or not _user_has_control(ctx, program_id):
            return
        try:
            await ctx.runtime.set_control(program_id, "program")
        except asyncio.CancelledError:
            raise
        except Exception as exc:            # the program was deleted meanwhile, or the runtime refused
            log.info("could not return control of %s to the program: %s", slug, exc)
            return
        log.info("control of %s returned to the program: no viewer for %d s", slug, int(self.control_grace))
        ctx.audit.log("system", "desktop.control_released", {"slug": slug, "reason": "no viewer"})
        with contextlib.suppress(Exception):
            ctx.programs.publish(program_id)

    def control_changed(self, ctx, program_id: int, slug: str, holder: str) -> None:
        """Called after an explicit control change. Taking control without a live view open
        (which the UI does not offer) starts the same countdown as closing the last view."""
        self._disarm(program_id)
        if holder == "user" and not self.fake and not self.count(program_id):
            self._arm(ctx, program_id, slug)

    def viewer_left(self, ctx, program_id: int, slug: str) -> None:
        if not self.count(program_id) and _user_has_control(ctx, program_id):
            self._arm(ctx, program_id, slug)

    def count(self, program_id: int) -> int:
        return len(self._sessions.get(program_id, ()))

    def add(self, program_id: int, ws: web.WebSocketResponse) -> None:
        self._sessions.setdefault(program_id, set()).add(ws)
        self._disarm(program_id)            # somebody is watching again

    def remove(self, program_id: int, ws: web.WebSocketResponse) -> None:
        group = self._sessions.get(program_id)
        if group is not None:
            group.discard(ws)
            if not group:
                self._sessions.pop(program_id, None)

    async def close_program(self, program_id: int) -> None:
        for ws in list(self._sessions.get(program_id, ())):
            with contextlib.suppress(Exception):
                await ws.close(code=1001, message=b"desktop going away")

    async def close_all(self) -> None:
        for program_id in list(self._release):
            self._disarm(program_id)
        for program_id in list(self._sessions):
            await self.close_program(program_id)


def _current_task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _user_has_control(ctx, program_id: int) -> bool:
    try:
        return (ctx.runtime.status(program_id) or {}).get("control") == "user"
    except Exception:
        return False


async def _ws_to_socket(ws: web.WebSocketResponse, writer: asyncio.StreamWriter) -> None:
    async for msg in ws:
        if msg.type == WSMsgType.BINARY:
            writer.write(msg.data)
            await writer.drain()
        elif msg.type == WSMsgType.TEXT:
            # RFB is binary; a text frame means a confused client.
            await ws.close(code=1003, message=b"binary frames only")
            return
        elif msg.type == WSMsgType.ERROR:
            return


async def _socket_to_ws(reader: asyncio.StreamReader, ws: web.WebSocketResponse) -> None:
    while True:
        data = await reader.read(READ_CHUNK)
        if not data:
            return
        await ws.send_bytes(data)   # awaits the transport's drain


async def vnc_handler(request: web.Request) -> web.StreamResponse:
    ctx = get_ctx(request)
    hub: VncHub = ctx.vnc
    row = require_program(request)
    # Browsers always send Origin on a WebSocket handshake; without it this is not our UI.
    if request.headers.get("Origin") is None or not origin_ok(request):
        raise ApiError(403, "Cross-origin request refused")
    if hub.fake:
        raise ApiError(503, "Live desktops are not available in simulation mode (CYBERTRON_FAKE=1)")
    if hub.count(row["id"]) >= MAX_VIEWERS_PER_PROGRAM:
        raise ApiError(429, "Too many viewers on this desktop")
    probe = web.WebSocketResponse(protocols=("binary",))
    if not probe.can_prepare(request).ok:
        raise ApiError(400, "WebSocket upgrade expected")

    # Connect before upgrading so a stopped desktop is a clean 503, not a dropped socket.
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(hub.socket_path(row["slug"]), limit=READ_CHUNK * 4), CONNECT_TIMEOUT
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise ApiError(503, f"The desktop is not running ({exc.__class__.__name__})")
    try:
        hub.verifier.check(writer.get_extra_info("socket"), row["slug"], "vnc")
    except PeerCredError:
        writer.close()
        raise ApiError(503, "The desktop socket is not served by this program's own user; refused")

    # No per-message compression: framebuffer data is already compressed and latency matters.
    ws = web.WebSocketResponse(
        protocols=("binary",), compress=False, max_msg_size=MAX_WS_MESSAGE, heartbeat=30.0, autoping=True,
    )
    try:
        await ws.prepare(request)
    except BaseException:
        writer.close()
        raise
    hub.add(row["id"], ws)
    ctx.audit.log("user", "desktop.view", {"slug": row["slug"]})
    up = asyncio.ensure_future(_ws_to_socket(ws, writer))
    down = asyncio.ensure_future(_socket_to_ws(reader, ws))
    try:
        done, pending = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception() if not task.cancelled() else None
            if exc is not None and not isinstance(exc, (ConnectionError, OSError)):
                log.warning("vnc proxy for %s ended with %r", row["slug"], exc)
    finally:
        for task in (up, down):
            task.cancel()
        for task in (up, down):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        hub.remove(row["id"], ws)
        if not getattr(request.app["ctx"], "closing", False):
            hub.viewer_left(ctx, row["id"], row["slug"])
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), 2)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(), 2)
    return ws


def setup_routes(app: web.Application) -> None:
    app.router.add_get(r"/api/programs/{id:\d+}/vnc", vnc_handler)
