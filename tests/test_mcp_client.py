"""The hand-written MCP client (cybertron/mcp.py) against scripts/mock_mcp.py over both
transports: Streamable HTTP (plain JSON and SSE replies) and stdio through the programd supervisor."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import unittest
from pathlib import Path

import aiohttp
from aiohttp import web

import mock_mcp
from cybertron import mcp
from cybertron.programd_client import ProgramdClient

ROOT = Path(__file__).resolve().parents[1]
MOCK = str(ROOT / "scripts" / "mock_mcp.py")


async def eventually(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


class HttpBase(unittest.IsolatedAsyncioTestCase):
    mock_kw: dict = {}
    server_kw: dict = {}
    headers: dict = {}

    async def asyncSetUp(self):
        self.mock = mock_mcp.MockMcp(**self.mock_kw)
        self.srv = mock_mcp.MockHttpServer(self.mock, **self.server_kw).start()
        self.addCleanup(self.srv.stop)
        self.http = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        self.addAsyncCleanup(self.http.close)
        self.changed = 0
        self.session = self.make()

    def make(self, url=None, headers=None, **kw):
        transport = mcp.HttpTransport(lambda: self.http, url or self.srv.url,
                                      self.headers if headers is None else headers, **kw)
        return mcp.McpSession(transport, on_list_changed=self._changed)

    def _changed(self):
        self.changed += 1

    def text(self, result):
        return mcp.format_result(result)


class HttpJsonTests(HttpBase):
    async def test_initialize_list_call(self):
        info = await self.session.connect(5)
        self.assertEqual(info, {"name": "mock-mcp", "version": "1.0.0", "protocol": "2025-11-25"})
        tools = await self.session.list_tools(5)
        self.assertEqual([t["name"] for t in tools], ["echo", "add", "fail", "slow", "big"])
        self.assertEqual(self.text(await self.session.call_tool("echo", {"text": "hi there"}, 5)), ("hi there", False))
        self.assertEqual(self.text(await self.session.call_tool("add", {"a": 2, "b": 3}, 5)), ("5", False))

        # lifecycle on the wire: initialize -> notifications/initialized -> the rest
        self.assertEqual(self.mock.methods(), ["initialize", "notifications/initialized", "tools/list", "tools/call",
                                               "tools/call"])
        init = self.mock.log[0]
        self.assertEqual(init["jsonrpc"], "2.0")
        self.assertEqual(init["params"]["protocolVersion"], "2025-11-25")
        self.assertEqual(init["params"]["clientInfo"]["name"], "cybertron")
        self.assertEqual(init["params"]["capabilities"], {})
        self.assertNotIn("id", self.mock.log[1])

        # headers: Accept lists both types; session id and protocol version follow initialize
        first, *later = self.srv.seen_headers
        self.assertIn("application/json", first["accept"])
        self.assertIn("text/event-stream", first["accept"])
        self.assertNotIn("mcp-session-id", first)
        self.assertNotIn("mcp-protocol-version", first)
        sid = next(iter(self.srv.sessions))
        for headers in later:
            self.assertEqual(headers["mcp-session-id"], sid)
            self.assertEqual(headers["mcp-protocol-version"], "2025-11-25")
            self.assertEqual(headers["content-type"], "application/json")

    async def test_is_error_and_protocol_error(self):
        self.assertEqual(self.text(await self.session.call_tool("fail", {}, 5)), ("mock failure", True))
        with self.assertRaises(mcp.McpError) as cm:
            await self.session.call_tool("nope", {}, 5)
        self.assertEqual((cm.exception.kind, cm.exception.code), ("rpc", -32602))
        self.assertIn("Unknown tool: nope", str(cm.exception))
        # the session survives a protocol error
        self.assertEqual(self.text(await self.session.call_tool("echo", {"text": "ok"}, 5))[0], "ok")

    async def test_timeout_sends_cancelled_notification(self):
        await self.session.connect(5)
        with self.assertRaises(mcp.McpError) as cm:
            await self.session.call_tool("slow", {"seconds": 1.5}, 0.3)
        self.assertEqual(cm.exception.kind, "timeout")
        await eventually(lambda: "notifications/cancelled" in self.mock.methods())
        cancelled = next(m for m in self.mock.log if m.get("method") == "notifications/cancelled")
        self.assertEqual(cancelled["params"]["requestId"], 2)
        # and the session is still usable
        self.assertEqual(self.text(await self.session.call_tool("echo", {"text": "after"}, 5))[0], "after")

    async def test_oversized_reply_is_refused(self):
        session = self.make(max_message=20_000)
        self.assertEqual(len(self.text(await session.call_tool("big", {"chars": 5000}, 5))[0]), 5000)
        with self.assertRaises(mcp.McpError) as cm:
            await session.call_tool("big", {"chars": 200_000}, 5)
        self.assertIn("larger than 20000 bytes", str(cm.exception))

    async def test_close_ends_the_session(self):
        await self.session.connect(5)
        sid = next(iter(self.srv.sessions))
        await self.session.close()
        self.assertEqual(self.srv.deleted, [sid])
        self.assertEqual(self.srv.sessions, {})

    async def test_unreachable_server(self):
        self.srv.stop()
        with self.assertRaises(mcp.McpError) as cm:
            await self.make().connect(5)
        self.assertEqual(cm.exception.kind, "transport")
        self.assertIn("could not reach", str(cm.exception))

    async def test_cancelling_the_caller_notifies_the_server(self):
        await self.session.connect(5)
        task = asyncio.ensure_future(self.session.call_tool("slow", {"seconds": 1}, 30))
        await eventually(lambda: "tools/call" in self.mock.methods())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await eventually(lambda: "notifications/cancelled" in self.mock.methods())


class HttpTruncatedReplyTests(HttpBase):
    server_kw = {"truncate": True}

    async def test_reply_cut_off_mid_body_is_a_transport_error(self):
        await self.session.connect(5)
        with self.assertRaises(mcp.McpError) as cm:
            await self.session.call_tool("echo", {"text": "x" * 5000}, 5)
        self.assertEqual(cm.exception.kind, "transport")
        self.assertIn("closed the connection before the reply was complete", str(cm.exception))
        # the session is still usable for requests that are answered in full
        self.assertEqual(len(await self.session.list_tools(5)), 5)


class HttpPaginationTests(HttpBase):
    mock_kw = {"page_size": 2, "extra_tools": 4}

    async def test_all_pages_are_fetched(self):
        tools = await self.session.list_tools(5)
        self.assertEqual(len(tools), 9)
        self.assertEqual(tools[-1]["name"], "tool_003")
        lists = [m for m in self.mock.log if m.get("method") == "tools/list"]
        self.assertEqual([m.get("params", {}).get("cursor") for m in lists], [None, "2", "4", "6", "8"])


class HttpOldProtocolTests(HttpBase):
    mock_kw = {"protocol": "2024-11-05"}

    async def test_older_revision_is_accepted_and_echoed(self):
        info = await self.session.connect(5)
        self.assertEqual(info["protocol"], "2024-11-05")
        await self.session.list_tools(5)
        self.assertEqual(self.srv.seen_headers[-1]["mcp-protocol-version"], "2024-11-05")


class HttpUnknownProtocolTests(HttpBase):
    mock_kw = {"protocol": "1999-01-01"}

    async def test_unsupported_revision_is_an_error(self):
        with self.assertRaises(mcp.McpError) as cm:
            await self.session.connect(5)
        self.assertIn("1999-01-01", str(cm.exception))
        self.assertFalse(self.session.initialized)


class HttpSessionExpiryTests(HttpBase):
    server_kw = {"expire_after": 3}

    async def test_stale_session_is_reinitialised(self):
        await self.session.connect(5)                       # initialize + initialized (1 counted request)
        for n in range(6):
            self.assertEqual(self.text(await self.session.call_tool("echo", {"text": str(n)}, 5))[0], str(n))
        methods = self.mock.methods()
        self.assertGreaterEqual(methods.count("initialize"), 2)
        self.assertEqual(methods.count("initialize"), methods.count("notifications/initialized"))
        # every call was answered exactly once
        self.assertEqual(methods.count("tools/call"), 6)


class HttpHeaderTests(HttpBase):
    server_kw = {"require_header": ("Authorization", "Bearer s3cr3t-token-value")}
    headers = {"Authorization": "Bearer s3cr3t-token-value"}

    async def test_secret_header_is_sent(self):
        self.assertEqual(self.text(await self.session.call_tool("echo", {"text": "x"}, 5))[0], "x")
        self.assertTrue(all(h.get("authorization") == "Bearer s3cr3t-token-value" for h in self.srv.seen_headers))

    async def test_refused_without_it_and_no_secret_in_errors(self):
        with self.assertRaises(mcp.McpError) as cm:
            await self.make(headers={"Authorization": "Bearer wrong-token-value"}).connect(5)
        self.assertIn("HTTP 401", str(cm.exception))
        self.assertIn("headers", str(cm.exception))
        self.assertNotIn("wrong-token-value", str(cm.exception))


class HttpSseTests(HttpBase):
    server_kw = {"sse": True}
    mock_kw = {"probe": True, "list_changed": True}

    async def test_sse_replies_ping_and_refused_server_requests(self):
        await self.session.connect(5)
        self.assertEqual([t["name"] for t in await self.session.list_tools(5)][:2], ["echo", "add"])
        text, err = self.text(await self.session.call_tool("echo", {"text": "hi"}, 10))
        # the server pinged us (answered) and asked for roots (refused: method not found)
        self.assertEqual((text, err), ("hi [ping:ok roots:-32601]", False))
        self.assertEqual(self.changed, 1)                   # notifications/tools/list_changed
        replies = [m for m in self.mock.log if isinstance(m, dict) and "method" not in m]
        self.assertEqual(replies[0], {"jsonrpc": "2.0", "id": "srv-1", "result": {}})
        self.assertEqual(replies[1]["error"]["code"], -32601)


class HttpSseResumeTests(HttpBase):
    server_kw = {"sse": True, "sse_disconnect": True}

    async def test_stream_closed_before_the_answer_is_resumed(self):
        text, _ = self.text(await self.session.call_tool("echo", {"text": "resumed"}, 10))
        self.assertEqual(text, "resumed")
        gets = [h for h in self.srv.seen_headers if "last-event-id" in h]
        self.assertEqual(len(gets), 1)
        self.assertEqual(gets[0]["accept"], "text/event-stream")
        self.assertIn("mcp-session-id", gets[0])


class RedirectTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mock = mock_mcp.MockMcp()
        self.target = mock_mcp.MockHttpServer(self.mock).start()
        self.addCleanup(self.target.stop)
        self.seen: list[dict] = []
        app = web.Application()
        app.router.add_post("/away", self._away)
        app.router.add_post("/moved", self._moved)
        app.router.add_post("/same", self._same)
        app.router.add_post("/mcp", self._proxy)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = "http://127.0.0.1:%d" % site._server.sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.runner.cleanup)
        self.http = aiohttp.ClientSession()
        self.addAsyncCleanup(self.http.close)

    async def _away(self, request):
        self.seen.append(dict(request.headers))
        raise web.HTTPTemporaryRedirect(self.target.url)

    async def _moved(self, request):
        raise web.HTTPFound("/mcp")

    async def _same(self, request):
        raise web.HTTPTemporaryRedirect("/mcp")

    async def _proxy(self, request):
        self.seen.append(dict(request.headers))
        return web.json_response({"jsonrpc": "2.0", "id": (await request.json())["id"], "result": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "same", "version": "1"}}})

    def make(self, path):
        return mcp.McpSession(mcp.HttpTransport(lambda: self.http, self.base + path, {"X-Api-Key": "key-123456"}))

    async def test_cross_origin_redirect_is_not_followed(self):
        with self.assertRaises(mcp.McpError) as cm:
            await self.make("/away").connect(5)
        self.assertIn("another origin", str(cm.exception))
        self.assertEqual(self.target.seen_headers, [])      # the secret never went there
        self.assertEqual(self.mock.log, [])

    async def test_method_changing_redirect_is_refused(self):
        with self.assertRaises(mcp.McpError) as cm:
            await self.make("/moved").connect(5)
        self.assertIn("redirect", str(cm.exception))

    async def test_same_origin_307_is_followed(self):
        session = self.make("/same")
        with self.assertRaises(mcp.McpError):               # /mcp answers every request like initialize
            await session.connect(5)
        self.assertEqual(self.seen[0]["X-Api-Key"], "key-123456")


# =============================================================================================
# stdio, through the real programd supervisor (in-process: ProgramdClient's simulation backend)
# =============================================================================================
class StdioBase(unittest.IsolatedAsyncioTestCase):
    flags: list = []

    async def asyncSetUp(self):
        self.programd = ProgramdClient(fake=True)
        self.programd.backend.mcp_local = True
        self.addAsyncCleanup(self.programd.close)
        self.changed = 0
        self.session = self.make()
        self.addAsyncCleanup(self.session.close)

    def make(self, command=None, args=None, sid="r1", env=None):
        spec = {"command": command or sys.executable, "args": [MOCK, "--stdio", *self.flags] if args is None else args,
                "env": env or {}}
        return mcp.McpSession(mcp.StdioTransport(self.programd, "scout", sid, spec), on_list_changed=self._changed)

    def _changed(self):
        self.changed += 1

    def sup(self):
        return self.programd.backend._mcp["scout"]


class StdioTests(StdioBase):
    flags = ["--page-size", "2", "--crash-tool"]

    async def test_initialize_pagination_call_is_error(self):
        info = await self.session.connect(10)
        self.assertEqual(info, {"name": "mock-mcp", "version": "1.0.0", "protocol": "2025-11-25"})
        tools = await self.session.list_tools(10)
        self.assertEqual([t["name"] for t in tools], ["echo", "add", "fail", "slow", "big", "crash"])
        self.assertEqual(mcp.format_result(await self.session.call_tool("echo", {"text": "héllo\nworld"}, 10)),
                         ("héllo\nworld", False))
        self.assertEqual(mcp.format_result(await self.session.call_tool("fail", {}, 10)), ("mock failure", True))
        with self.assertRaises(mcp.McpError) as cm:
            await self.session.call_tool("missing", {}, 10)
        self.assertEqual(cm.exception.kind, "rpc")
        status = self.sup().status()["servers"]
        self.assertEqual([(s["id"], s["alive"]) for s in status], [("r1", True)])
        self.assertIn("stdio server ready", status[0]["stderr"])

    async def test_timeout(self):
        await self.session.connect(10)
        with self.assertRaises(mcp.McpError) as cm:
            await self.session.call_tool("slow", {"seconds": 2}, 0.3)
        self.assertEqual(cm.exception.kind, "timeout")

    async def test_crash_is_reported_and_the_server_restarts_on_next_use(self):
        await self.session.connect(10)
        pid = self.sup().status()["servers"][0]["pid"]
        with self.assertRaises(mcp.McpError) as cm:
            await self.session.call_tool("crash", {}, 10)
        self.assertEqual(cm.exception.kind, "transport")
        self.assertIn("exited", str(cm.exception))
        self.assertIn("crash tool called", str(cm.exception))        # stderr tail for diagnostics
        # next use: started again, initialised again, works
        self.assertEqual(mcp.format_result(await self.session.call_tool("echo", {"text": "back"}, 10))[0], "back")
        self.assertNotEqual(self.sup().status()["servers"][0]["pid"], pid)
        self.assertEqual([c for c in self.programd.backend.mcp_calls if c[1] == "start"],
                         [("scout", "start", "r1")] * 2)

    async def test_killed_from_outside_is_restarted_transparently(self):
        await self.session.connect(10)
        os.kill(self.sup().status()["servers"][0]["pid"], signal.SIGKILL)
        await eventually(lambda: not self.sup().status()["servers"][0]["alive"])
        # nothing was delivered to the dead process, so the call is simply repeated on a new one
        self.assertEqual(mcp.format_result(await self.session.call_tool("add", {"a": 1, "b": 1}, 10))[0], "2")

    async def test_oversized_line_stops_the_server(self):
        await self.session.connect(10)
        self.sup().line_cap = 50_000
        await self.session.close()                          # restart with the smaller cap
        self.assertEqual(len(mcp.format_result(await self.session.call_tool("big", {"chars": 1000}, 10))[0]), 1000)
        with self.assertRaises(mcp.McpError) as cm:
            await self.session.call_tool("big", {"chars": 400_000}, 10)
        self.assertIn("longer than 50000 bytes", str(cm.exception))

    async def test_command_not_found(self):
        session = self.make(command="definitely-not-a-real-command-xyz", args=[], sid="r2")
        with self.assertRaises(mcp.McpError) as cm:
            await session.connect(5)
        self.assertIn("command not found", str(cm.exception))
        self.assertIn("npx needs Node.js", str(cm.exception))

    async def test_close_stops_the_process(self):
        await self.session.connect(10)
        pid = self.sup().status()["servers"][0]["pid"]
        await self.session.close()
        self.assertEqual(self.sup().status()["servers"], [])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class StdioProbeTests(StdioBase):
    flags = ["--probe", "--list-changed"]

    async def test_ping_is_answered_other_requests_refused_list_changed_seen(self):
        text, err = mcp.format_result(await self.session.call_tool("echo", {"text": "hi"}, 10))
        self.assertEqual((text, err), ("hi [ping:ok roots:-32601]", False))
        self.assertEqual(self.changed, 1)


class SimulationTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_is_off_in_plain_simulation_mode(self):
        programd = ProgramdClient(fake=True)
        programd.backend.mcp_local = False
        session = mcp.McpSession(mcp.StdioTransport(programd, "scout", "r1", {"command": "true"}))
        with self.assertRaises(mcp.McpError) as cm:
            await session.connect(5)
        self.assertIn("simulation mode", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
