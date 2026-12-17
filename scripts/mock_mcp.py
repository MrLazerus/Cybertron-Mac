#!/usr/bin/env python3
"""mock_mcp — a dependency-free mock MCP server for CYBERTRON tests and manual VM testing.

    python3 scripts/mock_mcp.py --stdio
    python3 scripts/mock_mcp.py --http --port 8765 [--host 127.0.0.1] [--sse]
                                [--require-header NAME=VALUE]

Speaks the Model Context Protocol (revision 2025-11-25; answers older revisions a client
asks for) over stdio (one JSON-RPC message per line) or Streamable HTTP (POST to ``/mcp``,
plain JSON replies, or SSE replies with ``--sse``). Standard library only.

Tools: ``echo(text)``, ``add(a, b)``, ``fail()`` (isError), ``slow(seconds)``, ``big(chars)``.

Options that exist for the test-suite:

    --page-size N       tools/list returns N tools per page (cursor pagination)
    --extra-tools N     also expose tool_000 … tool_<N-1>
    --crash-tool        also expose ``crash``: the process exits (stdio) / the connection is
                        dropped (HTTP) without an answer
    --probe             before answering a tools/call the server sends the client a ``ping``
                        and a ``roots/list`` request and appends what came back to the result
                        (stdio and --sse only)
    --list-changed      send notifications/tools/list_changed before each tools/call result
                        (stdio and --sse only)
    --expire-after N    HTTP: a session is forgotten after N requests (then: 404)
    --sse-disconnect    HTTP --sse: for tools/call, send only a priming event and close the
                        connection; the result is delivered on a GET with Last-Event-ID
    --protocol VERSION  always answer initialize with this protocol version
    --tools-file PATH   also expose the tool definitions in this JSON file (a list; read at
                        every tools/list, relative to the working directory; missing = none)
    --crash-echo-env N  when ``crash`` is called, print the value of environment variable N
                        to stderr before exiting (a server that logs its own token)
    --truncate          HTTP: answer tools/call with a JSON body that is cut off half-way
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

LATEST = "2025-11-25"
SUPPORTED = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "mock-mcp", "version": "1.0.0"}


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required}}


BASE_TOOLS = [
    _tool("echo", "Return the given text unchanged.", {"text": {"type": "string"}}, ["text"]),
    _tool("add", "Add two numbers.", {"a": {"type": "number"}, "b": {"type": "number"}}, ["a", "b"]),
    _tool("fail", "Always fails (the result has isError set).", {}, []),
    _tool("slow", "Sleep for the given number of seconds, then answer.", {"seconds": {"type": "number"}},
          ["seconds"]),
    _tool("big", "Return a text of the given number of characters.", {"chars": {"type": "integer"}}, ["chars"]),
]


class Crash(Exception):
    """The ``crash`` tool was called: die without answering."""


class MockMcp:
    """Transport-independent server logic. ``handle(msg, io)`` returns the reply to a request
    (None for notifications). ``io`` — when the transport can talk back before the reply — has
    ``request(message) -> reply | None`` and ``notify(message)``."""

    def __init__(self, *, page_size: int = 0, extra_tools: int = 0, crash_tool: bool = False,
                 probe: bool = False, list_changed: bool = False, protocol: str | None = None,
                 tools_file: str | None = None, crash_echo_env: str | None = None) -> None:
        self.tools_file = tools_file
        self.crash_echo_env = crash_echo_env
        self.page_size = page_size
        self.extra_tools = extra_tools
        self.crash_tool = crash_tool
        self.probe = probe
        self.list_changed = list_changed
        self.protocol = protocol
        self.log: list[dict] = []           # every message received, oldest first
        self.lock = threading.Lock()
        self._next = 0

    def tools(self) -> list[dict]:
        out = list(BASE_TOOLS)
        if self.crash_tool:
            out.append(_tool("crash", "Kill the server without an answer.", {}, []))
        for n in range(self.extra_tools):
            out.append(_tool("tool_%03d" % n, "Extra tool number %d." % n, {}, []))
        if self.tools_file:
            try:
                with open(self.tools_file, encoding="utf-8") as fh:
                    extra = json.load(fh)
            except (OSError, ValueError):
                extra = []
            out.extend(t for t in extra if isinstance(t, dict)) if isinstance(extra, list) else None
        return out

    def methods(self) -> list[str]:
        with self.lock:
            return [m.get("method") for m in self.log if isinstance(m, dict) and m.get("method")]

    # -- JSON-RPC ---------------------------------------------------------------------------
    @staticmethod
    def result(msg: dict, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": result}

    @staticmethod
    def error(msg: dict, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": code, "message": message}}

    def handle(self, msg: Any, io: Any = None, state: dict | None = None) -> dict | None:
        state = state if state is not None else {}
        with self.lock:
            self.log.append(msg)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        method = msg.get("method")
        if "id" not in msg:                 # notification
            if method == "notifications/initialized":
                state["ready"] = True
            return None
        if not isinstance(method, str):
            return None                     # a response to one of our requests; transports route those
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            wanted = params.get("protocolVersion")
            version = self.protocol or (wanted if wanted in SUPPORTED else LATEST)
            state["initialized"] = True
            return self.result(msg, {"protocolVersion": version, "capabilities": {"tools": {"listChanged": True}},
                                     "serverInfo": dict(SERVER_INFO), "instructions": "Mock server for tests."})
        if method == "ping":
            return self.result(msg, {})
        if not state.get("initialized"):
            return self.error(msg, -32002, "Server not initialized")
        if method == "tools/list":
            return self._list(msg, params)
        if method == "tools/call":
            return self._call(msg, params, io)
        return self.error(msg, -32601, "Method not found: %s" % method)

    def _list(self, msg: dict, params: dict) -> dict:
        tools = self.tools()
        cursor = params.get("cursor")
        start = 0
        if cursor is not None:
            try:
                start = int(cursor)
                if start < 0 or start > len(tools):
                    raise ValueError
            except (TypeError, ValueError):
                return self.error(msg, -32602, "Invalid cursor")
        if not self.page_size:
            return self.result(msg, {"tools": tools[start:]})
        end = start + self.page_size
        out: dict = {"tools": tools[start:end]}
        if end < len(tools):
            out["nextCursor"] = str(end)
        return self.result(msg, out)

    def _server_request(self, io: Any, method: str) -> str:
        with self.lock:
            self._next += 1
            rid = "srv-%d" % self._next
        reply = io.request({"jsonrpc": "2.0", "id": rid, "method": method})
        if not isinstance(reply, dict):
            return "none"
        if "error" in reply:
            return str((reply.get("error") or {}).get("code"))
        return "ok"

    def _call(self, msg: dict, params: dict, io: Any) -> dict:
        name = params.get("name")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        known = {t["name"] for t in self.tools()}
        if name not in known:
            return self.error(msg, -32602, "Unknown tool: %s" % name)
        suffix = ""
        if io is not None and self.list_changed:
            io.notify({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        if io is not None and self.probe:
            suffix = " [ping:%s roots:%s]" % (self._server_request(io, "ping"),
                                              self._server_request(io, "roots/list"))

        def text(value: str, **extra: Any) -> dict:
            return self.result(msg, {"content": [{"type": "text", "text": value + suffix}], "isError": False,
                                     **extra})

        if name == "echo":
            return text(str(args.get("text", "")))
        if name == "add":
            try:
                total = args["a"] + args["b"]
            except (KeyError, TypeError):
                return self.result(msg, {"content": [{"type": "text", "text": "a and b must be numbers"}],
                                         "isError": True})
            return text(str(total), structuredContent={"sum": total})
        if name == "fail":
            return self.result(msg, {"content": [{"type": "text", "text": "mock failure" + suffix}],
                                     "isError": True})
        if name == "slow":
            try:
                seconds = max(0.0, min(float(args.get("seconds", 1)), 3600.0))
            except (TypeError, ValueError):
                seconds = 1.0
            time.sleep(seconds)
            return text("slept %g s" % seconds)
        if name == "big":
            try:
                chars = max(0, min(int(args.get("chars", 1000)), 64 * 1024 * 1024))
            except (TypeError, ValueError):
                chars = 1000
            return text("x" * chars)
        if name == "crash":
            raise Crash()
        return text(name)


# =============================================================================================
# stdio
# =============================================================================================
class _StdioIO:
    def __init__(self, mock: MockMcp, state: dict, reader, writer) -> None:
        self.mock, self.state, self.reader, self.writer = mock, state, reader, writer
        self.backlog: list[dict] = []

    def send(self, message: dict) -> None:
        self.writer.write(json.dumps(message, separators=(",", ":")) + "\n")
        self.writer.flush()

    def notify(self, message: dict) -> None:
        self.send(message)

    def request(self, message: dict) -> dict | None:
        self.send(message)
        while True:
            line = self.reader.readline()
            if not line:
                return None
            try:
                incoming = json.loads(line)
            except ValueError:
                continue
            if isinstance(incoming, dict) and "method" not in incoming and incoming.get("id") == message["id"]:
                with self.mock.lock:
                    self.mock.log.append(incoming)
                return incoming
            self.backlog.append(incoming)


def serve_stdio(mock: MockMcp, reader=None, writer=None) -> int:
    reader = reader or sys.stdin
    writer = writer or sys.stdout
    state: dict = {}
    io = _StdioIO(mock, state, reader, writer)
    print("mock-mcp: stdio server ready", file=sys.stderr, flush=True)
    while True:
        if io.backlog:
            msg = io.backlog.pop(0)
        else:
            line = reader.readline()
            if not line:
                return 0
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                io.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
        try:
            reply = mock.handle(msg, io, state)
        except Crash:
            detail = ""
            if mock.crash_echo_env:
                detail = ": invalid token %s" % os.environ.get(mock.crash_echo_env, "")
            print("mock-mcp: crash tool called, exiting" + detail, file=sys.stderr, flush=True)
            os._exit(3)
        if reply is not None:
            io.send(reply)


# =============================================================================================
# Streamable HTTP
# =============================================================================================
class _SseIO:
    def __init__(self, server: "MockHttpServer", handler: "_Handler") -> None:
        self.server, self.handler = server, handler

    def notify(self, message: dict) -> None:
        self.handler.sse_event(message)

    def request(self, message: dict) -> dict | None:
        event = threading.Event()
        self.server.waiting[message["id"]] = [event, None]
        self.handler.sse_event(message)
        event.wait(5)
        return self.server.waiting.pop(message["id"])[1]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "MockHttpServer"

    def log_message(self, fmt, *args):      # noqa: D401 - quiet unless asked
        if self.server.verbose:
            sys.stderr.write("mock-mcp: " + fmt % args + "\n")

    # -- helpers -----------------------------------------------------------------------------
    def _plain(self, status: int, body: bytes = b"", ctype: str = "application/json", headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, status: int, obj: Any, headers: dict | None = None):
        self._plain(status, json.dumps(obj).encode("utf-8"), headers=headers)

    def _sse_start(self, headers: dict | None = None):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.close_connection = True

    def sse_event(self, message: dict | None, event_id: str | None = None, retry: int | None = None):
        lines = []
        if event_id is not None:
            lines.append("id: %s" % event_id)
        if retry is not None:
            lines.append("retry: %d" % retry)
        lines.append("data: %s" % (json.dumps(message) if message is not None else ""))
        self.wfile.write(("\n".join(lines) + "\n\n").encode("utf-8"))
        self.wfile.flush()

    def _authorised(self) -> bool:
        srv = self.server
        srv.seen_headers.append({k.lower(): v for k, v in self.headers.items()})
        if srv.require_header is not None:
            name, value = srv.require_header
            if self.headers.get(name) != value:
                self._json(401, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32001, "message": "Unauthorized: missing or wrong %s" % name}})
                return False
        return True

    def _session(self, creating: bool) -> dict | None:
        """The session state for this request; answers 400/404 itself and returns None."""
        srv = self.server
        sid = self.headers.get("Mcp-Session-Id")
        if creating:
            return {}
        if not sid:
            self._json(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32000, "message": "Bad Request: Mcp-Session-Id header is required"}})
            return None
        state = srv.sessions.get(sid)
        if state is None:
            self._json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Session not found"}})
            return None
        state["requests"] = state.get("requests", 0) + 1
        if srv.expire_after and state["requests"] > srv.expire_after:
            srv.sessions.pop(sid, None)
            self._json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Session expired"}})
            return None
        return state

    # -- methods -----------------------------------------------------------------------------
    def do_POST(self):                      # noqa: N802
        srv = self.server
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not self._authorised():
            return
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        is_request = isinstance(msg, dict) and "id" in msg and isinstance(msg.get("method"), str)
        creating = is_request and msg.get("method") == "initialize"
        state = self._session(creating)
        if state is None:
            return
        if not is_request:
            # A notification, or the client's answer to one of our requests.
            if isinstance(msg, dict) and "method" not in msg and msg.get("id") in srv.waiting:
                slot = srv.waiting[msg["id"]]
                slot[1] = msg
                slot[0].set()
                with srv.mock.lock:
                    srv.mock.log.append(msg)
            else:
                srv.mock.handle(msg, None, state)
            self._plain(202)
            return
        headers = {}
        if creating:
            sid = uuid.uuid4().hex
            srv.sessions[sid] = state
            headers["Mcp-Session-Id"] = sid
        is_call = msg.get("method") == "tools/call"
        if srv.sse and srv.sse_disconnect and is_call:
            try:
                reply = srv.mock.handle(msg, None, state)
            except Crash:
                self.close_connection = True
                self.connection.close()
                return
            event_id = uuid.uuid4().hex
            srv.parked[event_id] = reply
            self._sse_start(headers)
            self.sse_event(None, event_id=event_id, retry=20)
            return
        if srv.sse:
            self._sse_start(headers)
            self.sse_event(None, event_id="prime-%s" % uuid.uuid4().hex[:8])
            try:
                reply = srv.mock.handle(msg, _SseIO(srv, self), state)
            except Crash:
                self.connection.close()
                return
            self.sse_event(reply)
            return
        try:
            reply = srv.mock.handle(msg, None, state)
        except Crash:
            self.close_connection = True
            self.connection.close()
            return
        if srv.truncate and is_call:
            body = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[:len(body) // 2])
            self.wfile.flush()
            self.close_connection = True
            self.connection.close()
            return
        self._json(200, reply, headers)

    def do_GET(self):                       # noqa: N802
        srv = self.server
        if not self._authorised():
            return
        last = self.headers.get("Last-Event-ID")
        if last and last in srv.parked:
            self._sse_start()
            self.sse_event(srv.parked.pop(last), event_id=last + "-done")
            return
        self._plain(405, b"", headers={"Allow": "POST, DELETE"})

    def do_DELETE(self):                    # noqa: N802
        if not self._authorised():
            return
        sid = self.headers.get("Mcp-Session-Id")
        self.server.deleted.append(sid)
        self.server.sessions.pop(sid or "", None)
        self._plain(200, b"{}")


class MockHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        """A client that hangs up (timeout, cancelled call) is normal here: no traceback."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    def __init__(self, mock: MockMcp, host: str = "127.0.0.1", port: int = 0, *, sse: bool = False,
                 require_header: tuple[str, str] | None = None, expire_after: int = 0,
                 sse_disconnect: bool = False, verbose: bool = False, truncate: bool = False) -> None:
        super().__init__((host, port), _Handler)
        self.truncate = truncate
        self.mock = mock
        self.sse = sse
        self.require_header = require_header
        self.expire_after = expire_after
        self.sse_disconnect = sse_disconnect
        self.verbose = verbose
        self.sessions: dict[str, dict] = {}
        self.waiting: dict[str, list] = {}      # our request id -> [Event, reply]
        self.parked: dict[str, dict] = {}       # event id -> reply waiting for a GET
        self.deleted: list[str | None] = []
        self.seen_headers: list[dict] = []
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return "http://%s:%d/mcp" % (host, port)

    def start(self) -> "MockHttpServer":
        self._thread = threading.Thread(target=self.serve_forever, name="mock-mcp", daemon=True,
                                        kwargs={"poll_interval": 0.05})
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
        if self._thread is not None:
            self._thread.join(5)


def _header_arg(text: str) -> tuple[str, str]:
    name, sep, value = text.partition("=")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError("expected NAME=VALUE")
    return name.strip(), value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mock_mcp", description="Mock MCP server (stdio or Streamable HTTP)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stdio", action="store_true")
    mode.add_argument("--http", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--sse", action="store_true", help="HTTP: answer requests with an SSE stream")
    parser.add_argument("--require-header", type=_header_arg, default=None, metavar="NAME=VALUE")
    parser.add_argument("--page-size", type=int, default=0)
    parser.add_argument("--extra-tools", type=int, default=0)
    parser.add_argument("--crash-tool", action="store_true")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--list-changed", action="store_true")
    parser.add_argument("--expire-after", type=int, default=0)
    parser.add_argument("--sse-disconnect", action="store_true")
    parser.add_argument("--protocol", default=None)
    parser.add_argument("--tools-file", default=None)
    parser.add_argument("--crash-echo-env", default=None, metavar="NAME")
    parser.add_argument("--truncate", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    ns = parser.parse_args(argv)
    mock = MockMcp(page_size=ns.page_size, extra_tools=ns.extra_tools, crash_tool=ns.crash_tool,
                   probe=ns.probe, list_changed=ns.list_changed, protocol=ns.protocol,
                   tools_file=ns.tools_file, crash_echo_env=ns.crash_echo_env)
    if ns.stdio:
        return serve_stdio(mock)
    server = MockHttpServer(mock, ns.host, ns.port, sse=ns.sse, require_header=ns.require_header,
                            expire_after=ns.expire_after, sse_disconnect=ns.sse_disconnect, verbose=ns.verbose,
                            truncate=ns.truncate)
    print("mock-mcp: listening on %s%s" % (server.url, " (SSE replies)" if ns.sse else ""), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
