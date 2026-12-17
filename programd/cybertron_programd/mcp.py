"""Supervisor for stdio MCP servers (SPEC section 3, "MCP").

An MCP server with the ``stdio`` transport is an ordinary command that runs as the program's own
Linux user. programd starts it, keeps it alive between requests and shuttles JSON-RPC messages —
one per line — between the control server and the server process's stdin/stdout. programd does not speak
the MCP protocol itself: it never looks inside a message beyond its ``id``.

Limits enforced here: at most ``MAX_SERVERS`` live servers, ``LINE_CAP`` bytes per message in
either direction, a small ring buffer of stderr for diagnostics, and the whole process group
is killed on stop and on daemon shutdown. A server that died is started again by the next
``start`` call.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .files import PathOutsideHome, confine_to_home

log = logging.getLogger("programd.mcp")

MAX_SERVERS = 8
LINE_CAP = 8 * 1024 * 1024
STDERR_LINES = 60
STDERR_LINE_CHARS = 500
STDERR_TAIL_CHARS = 4000
OTHERS_MAX = 256                 # server->client messages kept until somebody collects them
WAITERS_MAX = 256
MAX_ARGS = 64
MAX_ENV = 50
MAX_WAIT_S = 3600.0
KILL_GRACE_S = 2.0
KEPT_DEAD = 16

ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class McpBadRequest(Exception):
    """The request is malformed (HTTP 400)."""


class McpLimit(Exception):
    """Too many servers (HTTP 409)."""


class McpGone(Exception):
    """The server is not running. ``delivered`` says whether the caller's message reached it."""

    def __init__(self, message: str, delivered: bool, stderr: str = "", exit_code: int | None = None):
        super().__init__(message)
        self.delivered = delivered
        self.stderr = stderr
        self.exit_code = exit_code


def _key(rpc_id: Any) -> str:
    return json.dumps(rpc_id, sort_keys=True)


def _kill_group(pgid: int, sig: int) -> None:
    if pgid <= 1 or pgid == os.getpgrp():
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, sig)


@dataclass
class _Server:
    sid: str
    spec: str
    command: str
    proc: asyncio.subprocess.Process
    pgid: int
    started_at: float = field(default_factory=time.time)
    waiters: dict[str, asyncio.Future] = field(default_factory=dict)
    others: deque = field(default_factory=deque)
    others_event: asyncio.Event = field(default_factory=asyncio.Event)
    dead_event: asyncio.Event = field(default_factory=asyncio.Event)
    stderr: deque = field(default_factory=lambda: deque(maxlen=STDERR_LINES))
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tasks: list = field(default_factory=list)
    dead: bool = False
    exit_code: int | None = None
    reason: str = ""
    stopped: bool = False

    def stderr_tail(self) -> str:
        return "\n".join(self.stderr)[-STDERR_TAIL_CHARS:]

    def gone(self, delivered: bool) -> McpGone:
        what = self.reason or ("the MCP server exited (code %s)" % self.exit_code if self.exit_code is not None
                               else "the MCP server is not running")
        return McpGone(what, delivered, self.stderr_tail(), self.exit_code)


# The control server refuses these too (api_resources.RESERVED_ENV); checked again here.
_RESERVED_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "DISPLAY", "PYTHONPATH", "PYTHONHOME", "LD_PRELOAD",
    "LD_LIBRARY_PATH", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "CDP_PORT",
    "DISPLAY_NUM", "GEOMETRY", "INTERNET", "IFS", "BASH_ENV", "ENV",
})


class McpSupervisor:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.max_servers = MAX_SERVERS
        self.line_cap = LINE_CAP
        self._servers: dict[str, _Server] = {}
        self._lock = asyncio.Lock()         # start/stop are serialised

    # ---- start ------------------------------------------------------------------------------
    @staticmethod
    def _check_spec(body: dict) -> tuple[str, str, list[str], dict[str, str], str]:
        sid = body.get("id")
        if not isinstance(sid, str) or not ID_RE.match(sid):
            raise McpBadRequest("id must match [A-Za-z0-9_.-]{1,64}")
        command = body.get("command")
        if not isinstance(command, str) or not command.strip() or "\x00" in command or "\n" in command:
            raise McpBadRequest("command is required")
        args = body.get("args") or []
        if (not isinstance(args, list) or len(args) > MAX_ARGS
                or any(not isinstance(a, str) or "\x00" in a for a in args)):
            raise McpBadRequest("args must be a list of at most %d strings" % MAX_ARGS)
        env = body.get("env") or {}
        if not isinstance(env, dict) or len(env) > MAX_ENV:
            raise McpBadRequest("env must be an object of at most %d variables" % MAX_ENV)
        for key, value in env.items():
            if not isinstance(key, str) or not _ENV_KEY_RE.match(key) or not isinstance(value, str) \
                    or "\x00" in value:
                raise McpBadRequest("env must map variable names to strings")
            if key in _RESERVED_ENV or key.startswith("CYBERTRON_"):
                raise McpBadRequest("%s is reserved and cannot be set for an MCP server" % key)
        cwd = body.get("cwd") or ""
        if not isinstance(cwd, str):
            raise McpBadRequest("cwd must be a string")
        return sid, command.strip(), list(args), dict(env), cwd

    def _alive(self) -> list[_Server]:
        return [s for s in self._servers.values() if not s.dead]

    def _resolve(self, command: str, cwd: Path, env: dict[str, str]) -> str:
        if command == "~" or command.startswith("~/"):
            command = str(Path(self.cfg.home) / command[2:])
        if "/" in command:
            path = Path(command) if os.path.isabs(command) else cwd / command
            if not path.is_file() or not os.access(path, os.X_OK):
                raise McpBadRequest("command %s does not exist or is not executable" % command)
            return str(path)
        found = shutil.which(command, path=env.get("PATH"))
        if not found:
            raise McpBadRequest(
                "command not found: %s. It must be installed for this program's user and be on its PATH "
                "(npx needs Node.js, uvx needs uv); an absolute path also works." % command)
        return found

    async def start(self, body: dict) -> dict:
        sid, command, args, extra_env, cwd_raw = self._check_spec(body)
        spec = hashlib.sha256(json.dumps([command, args, sorted(extra_env.items()), cwd_raw]).encode()).hexdigest()
        async with self._lock:
            old = self._servers.get(sid)
            if old is not None and not old.dead and old.spec == spec:
                return {"ok": True, "id": sid, "pid": old.proc.pid, "started": False}
            if old is not None:
                await self._stop(old)
            if len(self._alive()) >= self.max_servers:
                raise McpLimit("this program already runs %d MCP servers (the limit)" % self.max_servers)
            try:
                cwd = confine_to_home(self.cfg.home, cwd_raw or None)
            except PathOutsideHome as exc:
                raise McpBadRequest("cwd: %s" % exc) from None
            if not cwd.is_dir():
                raise McpBadRequest("cwd is not a directory: %s" % cwd_raw)
            # Like any process the program starts, minus the resource secrets of its shell: an MCP
            # server gets exactly the variables configured for it.
            env = self.cfg.child_env(with_secrets=False)
            home = Path(self.cfg.home)
            extra_path = [str(p) for p in (home / ".local" / "bin", home / "bin") if p.is_dir()]
            env["PATH"] = os.pathsep.join([*extra_path, env.get("PATH") or os.defpath])
            env.update(extra_env)
            exe = self._resolve(command, cwd, env)
            try:
                proc = await asyncio.create_subprocess_exec(
                    exe, *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, env=env, cwd=str(cwd), start_new_session=True,
                    limit=self.line_cap)
            except (OSError, ValueError) as exc:
                raise McpBadRequest("could not start %s: %s" % (command, exc)) from None
            srv = _Server(sid=sid, spec=spec, command=command, proc=proc, pgid=proc.pid)
            srv.tasks = [asyncio.ensure_future(self._read_stdout(srv)),
                         asyncio.ensure_future(self._read_stderr(srv))]
            self._servers[sid] = srv
            self._prune()
            log.info("mcp %s: started %s (pid %s)", sid, command, proc.pid)
            return {"ok": True, "id": sid, "pid": proc.pid, "started": True}

    def _prune(self) -> None:
        dead = [s for s in self._servers.values() if s.dead]
        for srv in sorted(dead, key=lambda s: s.started_at)[:max(0, len(dead) - KEPT_DEAD)]:
            self._servers.pop(srv.sid, None)

    # ---- pipes ------------------------------------------------------------------------------
    def _route(self, srv: _Server, msg: Any) -> None:
        for item in msg if isinstance(msg, list) else [msg]:
            if not isinstance(item, dict):
                continue
            if "method" not in item and "id" in item:
                future = srv.waiters.get(_key(item["id"]))
                if future is not None and not future.done():
                    future.set_result(item)
                continue                    # an answer nobody waits for is dropped
            if len(srv.others) >= OTHERS_MAX:
                srv.others.popleft()
            srv.others.append(item)
            srv.others_event.set()

    async def _read_stdout(self, srv: _Server) -> None:
        reader = srv.proc.stdout
        assert reader is not None
        try:
            while True:
                try:
                    line = await reader.readuntil(b"\n")
                except asyncio.IncompleteReadError as exc:
                    line = exc.partial
                    if not line:
                        break
                except (asyncio.LimitOverrunError, ValueError):
                    srv.reason = ("the MCP server wrote a message longer than %d bytes and was stopped"
                                  % self.line_cap)
                    break
                except (ConnectionError, OSError):
                    break
                text = line.strip()
                if not text:
                    continue
                if len(text) > self.line_cap:
                    srv.reason = ("the MCP server wrote a message longer than %d bytes and was stopped"
                                  % self.line_cap)
                    break
                try:
                    msg = json.loads(text.decode("utf-8"))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    # stdout is reserved for protocol messages, but banners happen.
                    srv.stderr.append("[stdout] " + text[:STDERR_LINE_CHARS].decode("utf-8", "replace"))
                    continue
                self._route(srv, msg)
        finally:
            _kill_group(srv.pgid, signal.SIGTERM)
            with contextlib.suppress(Exception):
                srv.exit_code = await asyncio.wait_for(srv.proc.wait(), KILL_GRACE_S)
            if srv.proc.returncode is None:
                _kill_group(srv.pgid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    srv.exit_code = await asyncio.wait_for(srv.proc.wait(), 5)
            await asyncio.sleep(0)          # let the stderr reader take the last lines
            srv.dead = True
            srv.dead_event.set()
            if not srv.stopped:
                log.info("mcp %s: %s exited (code %s)%s", srv.sid, srv.command, srv.exit_code,
                         ": " + srv.reason if srv.reason else "")

    async def _read_stderr(self, srv: _Server) -> None:
        reader = srv.proc.stderr
        assert reader is not None
        pending = b""
        with contextlib.suppress(ConnectionError, OSError):
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                pending += chunk
                *lines, pending = pending.split(b"\n")
                if len(pending) > 4 * STDERR_LINE_CHARS:
                    lines.append(pending)
                    pending = b""
                for raw in lines:
                    text = raw.decode("utf-8", "replace").rstrip()
                    if text:
                        srv.stderr.append(text[:STDERR_LINE_CHARS])
        if pending.strip():
            srv.stderr.append(pending.decode("utf-8", "replace").strip()[:STDERR_LINE_CHARS])

    # ---- request ----------------------------------------------------------------------------
    async def request(self, body: dict) -> dict:
        """Write ``send`` (a list of messages) to the server, then — when ``wait_id`` is given —
        wait for the response with that id. Returns early, with ``response: null``, as soon as
        the server sends anything else (its own requests and notifications, in ``messages``);
        the caller handles those and calls again with the same ``wait_id``."""
        sid = body.get("id")
        if not isinstance(sid, str) or not ID_RE.match(sid):
            raise McpBadRequest("id must match [A-Za-z0-9_.-]{1,64}")
        send = body.get("send") or []
        if not isinstance(send, list) or any(not isinstance(m, dict) for m in send):
            raise McpBadRequest("send must be a list of JSON-RPC messages")
        has_wait = "wait_id" in body and body["wait_id"] is not None
        wait_id = body.get("wait_id")
        if has_wait and (isinstance(wait_id, bool) or not isinstance(wait_id, (str, int))):
            raise McpBadRequest("wait_id must be a string or an integer")
        try:
            timeout = float(body.get("timeout") or 60)
        except (TypeError, ValueError):
            raise McpBadRequest("timeout must be a number") from None
        timeout = max(0.05, min(timeout, MAX_WAIT_S))
        srv = self._servers.get(sid)
        if srv is None:
            raise McpGone("the MCP server is not running", delivered=False)
        if srv.dead:
            raise srv.gone(delivered=False)
        lines: list[bytes] = []
        for msg in send:
            data = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(data) > self.line_cap:
                raise McpBadRequest("message exceeds %d bytes" % self.line_cap)
            lines.append(data + b"\n")
        key = _key(wait_id) if has_wait else ""
        future: asyncio.Future | None = None
        if has_wait:
            future = srv.waiters.get(key)
            if future is None:
                if len(srv.waiters) >= WAITERS_MAX:
                    srv.waiters.pop(next(iter(srv.waiters)))
                future = srv.waiters[key] = asyncio.get_running_loop().create_future()
        if lines:
            try:
                async with srv.write_lock:
                    assert srv.proc.stdin is not None
                    srv.proc.stdin.write(b"".join(lines))
                    await srv.proc.stdin.drain()
            except (ConnectionError, OSError, RuntimeError):
                srv.waiters.pop(key, None)
                raise srv.gone(delivered=False) from None
        if future is None:
            return {"ok": True, "response": None, "messages": []}
        deadline = time.monotonic() + timeout
        while True:
            if future.done():
                srv.waiters.pop(key, None)
                return {"ok": True, "response": future.result(), "messages": self._drain(srv)}
            if srv.others:
                return {"ok": True, "response": None, "messages": self._drain(srv)}
            if srv.dead:
                srv.waiters.pop(key, None)
                raise srv.gone(delivered=True)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                srv.waiters.pop(key, None)
                return {"ok": True, "response": None, "messages": [], "timeout": True}
            watch = [asyncio.ensure_future(srv.others_event.wait()), asyncio.ensure_future(srv.dead_event.wait())]
            try:
                await asyncio.wait([future, *watch], timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                srv.waiters.pop(key, None)      # the caller went away
                raise
            finally:
                for task in watch:
                    task.cancel()

    @staticmethod
    def _drain(srv: _Server) -> list:
        out = list(srv.others)
        srv.others.clear()
        srv.others_event.clear()
        return out

    # ---- stop / status ----------------------------------------------------------------------
    async def _stop(self, srv: _Server) -> bool:
        was_alive = not srv.dead
        srv.stopped = True
        if was_alive:
            with contextlib.suppress(Exception):
                if srv.proc.stdin is not None:
                    srv.proc.stdin.close()
            _kill_group(srv.pgid, signal.SIGTERM)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(srv.dead_event.wait(), KILL_GRACE_S + 0.5)
            _kill_group(srv.pgid, signal.SIGKILL)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(srv.dead_event.wait(), 6)
        for task in srv.tasks:
            if not task.done():
                task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*srv.tasks, return_exceptions=True)
        # Release the pipes now rather than when the object is collected (which may be after
        # the event loop is gone).
        transport = getattr(srv.proc, "_transport", None)
        with contextlib.suppress(Exception):
            if transport is not None:
                transport.close()
        for _ in range(3):
            await asyncio.sleep(0)
        srv.dead = True
        srv.dead_event.set()
        self._servers.pop(srv.sid, None)
        return was_alive

    async def stop(self, sid: str | None = None) -> int:
        """Stop one server, or all of them. Returns how many live servers were stopped."""
        async with self._lock:
            targets = list(self._servers.values()) if sid is None else (
                [self._servers[sid]] if sid in self._servers else [])
            results = await asyncio.gather(*(self._stop(srv) for srv in targets), return_exceptions=True)
            return sum(1 for r in results if r is True)

    def status(self) -> dict:
        servers = []
        for srv in self._servers.values():
            servers.append({
                "id": srv.sid, "command": srv.command, "pid": srv.proc.pid, "alive": not srv.dead,
                "exit_code": srv.exit_code, "started_at": srv.started_at, "error": srv.reason,
                "stderr": srv.stderr_tail(),
            })
        return {"ok": True, "servers": servers, "max": self.max_servers}

    async def close(self) -> None:
        """Daemon shutdown: no MCP server outlives programd."""
        with contextlib.suppress(Exception):
            await self.stop(None)
        for srv in list(self._servers.values()):       # belt and braces if the lock path failed
            _kill_group(srv.pgid, signal.SIGKILL)
