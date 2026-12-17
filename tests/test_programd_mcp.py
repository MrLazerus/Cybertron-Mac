"""programd's stdio MCP supervisor (/v1/mcp/*): start, request shuttling, limits, cleanup."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import aiohttp

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_programd_tools import make_config  # noqa: E402

from cybertron_programd.mcp import McpBadRequest, McpGone, McpLimit, McpSupervisor  # noqa: E402
from cybertron_programd.server import serve  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MOCK = str(ROOT / "scripts" / "mock_mcp.py")
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}


def spec(sid="a", *flags, **over):
    return {"id": sid, "command": sys.executable, "args": [MOCK, "--stdio", *flags], **over}


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def gone(pid, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while alive(pid):
        if loop.time() > deadline:
            raise AssertionError("process %d still alive" % pid)
        await asyncio.sleep(0.02)


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.cfg = make_config(self.base)
        self.cfg.ensure_dirs()
        self.sup = McpSupervisor(self.cfg)
        self.addAsyncCleanup(self.sup.close)

    async def test_start_is_idempotent_and_request_round_trips(self):
        first = await self.sup.start(spec())
        self.assertTrue(first["ok"] and first["started"] and first["pid"] > 0)
        again = await self.sup.start(spec())
        self.assertEqual((again["started"], again["pid"]), (False, first["pid"]))
        out = await self.sup.request({"id": "a", "send": [INIT], "wait_id": 1, "timeout": 10})
        self.assertEqual(out["response"]["result"]["serverInfo"]["name"], "mock-mcp")
        self.assertEqual(out["messages"], [])
        # a notification: nothing to wait for
        out = await self.sup.request({"id": "a", "send": [{"jsonrpc": "2.0", "method": "notifications/initialized"}],
                                      "wait_id": None, "timeout": 1})
        self.assertEqual((out["ok"], out["response"]), (True, None))
        # a different command line under the same id replaces the process
        changed = await self.sup.start(spec("a", "--page-size", "2"))
        self.assertTrue(changed["started"])
        self.assertNotEqual(changed["pid"], first["pid"])
        await gone(first["pid"])

    async def test_timeout_keeps_the_server_and_a_late_reply_is_not_mixed_up(self):
        await self.sup.start(spec())
        await self.sup.request({"id": "a", "send": [INIT], "wait_id": 1, "timeout": 10})
        slow = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "slow", "arguments": {"seconds": 0.6}}}
        out = await self.sup.request({"id": "a", "send": [slow], "wait_id": 2, "timeout": 0.1})
        self.assertEqual((out["response"], out.get("timeout")), (None, True))
        echo = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "x"}}}
        out = await self.sup.request({"id": "a", "send": [echo], "wait_id": 3, "timeout": 10})
        self.assertEqual(out["response"]["id"], 3)
        self.assertEqual(out["response"]["result"]["content"][0]["text"], "x")

    async def test_server_requests_are_handed_to_the_caller(self):
        await self.sup.start(spec("a", "--probe"))
        await self.sup.request({"id": "a", "send": [INIT], "wait_id": 1, "timeout": 10})
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "x"}}}
        out = await self.sup.request({"id": "a", "send": [call], "wait_id": 2, "timeout": 10})
        self.assertIsNone(out["response"])
        self.assertEqual([m["method"] for m in out["messages"]], ["ping"])
        reply = {"jsonrpc": "2.0", "id": out["messages"][0]["id"], "result": {}}
        out = await self.sup.request({"id": "a", "send": [reply], "wait_id": 2, "timeout": 10})
        self.assertEqual([m["method"] for m in out["messages"]], ["roots/list"])
        refuse = {"jsonrpc": "2.0", "id": out["messages"][0]["id"], "error": {"code": -32601, "message": "no"}}
        out = await self.sup.request({"id": "a", "send": [refuse], "wait_id": 2, "timeout": 10})
        self.assertEqual(out["response"]["result"]["content"][0]["text"], "x [ping:ok roots:-32601]")

    async def test_bad_requests(self):
        for bad in ({}, {"id": "a"}, {"id": "../x", "command": "true"}, {"id": "a", "command": ""},
                    {"id": "a", "command": "true", "args": "one string"}, {"id": "a", "command": "true", "args": [1]},
                    {"id": "a", "command": "true", "env": {"bad name": "x"}},
                    {"id": "a", "command": "true", "env": {"LD_PRELOAD": "/x.so"}},
                    {"id": "a", "command": "true", "cwd": "/etc"}, {"id": "a", "command": "true", "cwd": "../.."},
                    {"id": "a", "command": "no-such-command-anywhere-xyz"}):
            with self.assertRaises(McpBadRequest, msg=repr(bad)):
                await self.sup.start(bad)
        self.assertEqual(self.sup.status()["servers"], [])
        with self.assertRaises(McpGone) as cm:
            await self.sup.request({"id": "nope", "send": [INIT], "wait_id": 1, "timeout": 1})
        self.assertFalse(cm.exception.delivered)
        await self.sup.start(spec())
        for bad in ({"id": "a", "send": "x"}, {"id": "a", "send": ["x"]}, {"id": "a", "send": [INIT], "timeout": "soon"}):
            with self.assertRaises(McpBadRequest, msg=repr(bad)):
                await self.sup.request(bad)

    async def test_environment_and_working_directory(self):
        (self.cfg.home / "work").mkdir()
        script = ("import os, sys, json\n"
                  "print(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'cwd': os.getcwd(), "
                  "'mine': os.environ.get('MCP_TOKEN'), 'program': os.environ.get('CY_SECRET'), "
                  "'home': os.environ.get('HOME')}}), flush=True)\nsys.stdin.read()\n")
        await self.sup.start({"id": "env", "command": sys.executable, "args": ["-c", script],
                              "env": {"MCP_TOKEN": "tok"}, "cwd": "work"})
        out = await self.sup.request({"id": "env", "send": [], "wait_id": 1, "timeout": 10})
        result = out["response"]["result"]
        self.assertEqual(result["cwd"], str(self.cfg.home / "work"))
        self.assertEqual(result["mine"], "tok")
        self.assertEqual(result["home"], str(self.cfg.home))
        # the program's resource secrets (env file) are not handed to MCP servers
        self.assertIsNone(result["program"])

    async def test_at_most_eight_servers(self):
        self.sup.max_servers = 3
        pids = [(await self.sup.start(spec("s%d" % i)))["pid"] for i in range(3)]
        with self.assertRaises(McpLimit):
            await self.sup.start(spec("s3"))
        self.assertEqual(len(self.sup.status()["servers"]), 3)
        self.assertEqual(await self.sup.stop("s0"), 1)
        await gone(pids[0])
        await self.sup.start(spec("s3"))                    # room again
        self.assertEqual(McpSupervisor(self.cfg).max_servers, 8)
        self.assertEqual(await self.sup.stop(None), 3)
        for pid in pids:
            await gone(pid)
        self.assertEqual(self.sup.status()["servers"], [])

    async def test_crash_is_reported_with_stderr_and_exit_code(self):
        await self.sup.start(spec("a", "--crash-tool"))
        await self.sup.request({"id": "a", "send": [INIT], "wait_id": 1, "timeout": 10})
        crash = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "crash", "arguments": {}}}
        with self.assertRaises(McpGone) as cm:
            await self.sup.request({"id": "a", "send": [crash], "wait_id": 2, "timeout": 10})
        self.assertTrue(cm.exception.delivered)
        self.assertEqual(cm.exception.exit_code, 3)
        self.assertIn("crash tool called", cm.exception.stderr)
        status = self.sup.status()["servers"][0]
        self.assertEqual((status["alive"], status["exit_code"]), (False, 3))
        # a dead server does not count against the limit and is replaced by the next start
        self.assertTrue((await self.sup.start(spec("a", "--crash-tool")))["started"])

    async def test_oversized_line_kills_the_server(self):
        self.sup.line_cap = 20_000
        pid = (await self.sup.start(spec()))["pid"]
        await self.sup.request({"id": "a", "send": [INIT], "wait_id": 1, "timeout": 10})
        big = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "big", "arguments": {"chars": 100_000}}}
        with self.assertRaises(McpGone) as cm:
            await self.sup.request({"id": "a", "send": [big], "wait_id": 2, "timeout": 10})
        self.assertIn("longer than 20000 bytes", str(cm.exception))
        await gone(pid)

    async def test_non_json_output_goes_to_the_stderr_buffer(self):
        script = ("import sys, json\nprint('hello, I am chatty', flush=True)\n"
                  "print('to stderr', file=sys.stderr, flush=True)\n"
                  "print(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {}}), flush=True)\nsys.stdin.read()\n")
        await self.sup.start({"id": "chat", "command": sys.executable, "args": ["-c", script]})
        out = await self.sup.request({"id": "chat", "send": [], "wait_id": 1, "timeout": 10})
        self.assertEqual(out["response"]["result"], {})
        await asyncio.sleep(0.1)
        stderr = self.sup.status()["servers"][0]["stderr"]
        self.assertIn("[stdout] hello, I am chatty", stderr)
        self.assertIn("to stderr", stderr)

    async def test_close_kills_the_whole_process_group(self):
        script = ("import subprocess, sys\n"
                  "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
                  "print('{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"child\":%d}}' % child.pid, flush=True)\n"
                  "sys.stdin.read()\nimport time; time.sleep(600)\n")
        pid = (await self.sup.start({"id": "tree", "command": sys.executable, "args": ["-c", script]}))["pid"]
        out = await self.sup.request({"id": "tree", "send": [], "wait_id": 1, "timeout": 10})
        child = out["response"]["result"]["child"]
        self.assertTrue(alive(pid) and alive(child))
        await self.sup.close()
        await gone(pid)
        await gone(child)


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        self.cfg = make_config(self.base)
        self.stop = asyncio.Event()
        self.server = asyncio.create_task(serve(self.cfg, self.stop))
        for _ in range(100):
            if self.cfg.socket_path.exists():
                break
            await asyncio.sleep(0.02)
        self.http = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(self.cfg.socket_path)))
        self.stopped = False

    async def shutdown(self):
        if not self.stopped:
            self.stopped = True
            await self.http.close()
            self.stop.set()
            await asyncio.wait_for(self.server, 15)

    async def asyncTearDown(self):
        await self.shutdown()
        shutil.rmtree(self.base, ignore_errors=True)

    async def post(self, path, body, expect=200):
        async with self.http.post("http://programd/v1/mcp/" + path, json=body) as r:
            self.assertEqual(r.status, expect, await r.text())
            return await r.json()

    async def test_endpoints(self):
        started = await self.post("start", spec("r7", "--crash-tool"))
        self.assertEqual((started["ok"], started["id"], started["started"]), (True, "r7", True))
        out = await self.post("request", {"id": "r7", "send": [INIT], "wait_id": 1, "timeout": 10})
        self.assertEqual(out["response"]["result"]["protocolVersion"], "2025-11-25")
        async with self.http.get("http://programd/v1/mcp/status") as r:
            status = await r.json()
        self.assertEqual((status["max"], [(s["id"], s["alive"]) for s in status["servers"]]), (8, [("r7", True)]))
        self.assertEqual(status["servers"][0]["command"], sys.executable)

        # errors: 400 for a bad body, 409 at the limit, a dead server is a 200 with dead: true
        self.assertIn("error", await self.post("start", {"id": "x"}, expect=400))
        async with self.http.post("http://programd/v1/mcp/start", data=b"not json") as r:
            self.assertEqual(r.status, 400)
        crash = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "crash", "arguments": {}}}
        out = await self.post("request", {"id": "r7", "send": [crash], "wait_id": 2, "timeout": 10})
        self.assertEqual((out["ok"], out["dead"], out["delivered"], out["exit_code"]), (False, True, True, 3))
        self.assertIn("crash tool called", out["stderr"])
        out = await self.post("request", {"id": "missing", "send": [INIT], "wait_id": 1, "timeout": 1})
        self.assertEqual((out["dead"], out["delivered"]), (True, False))

        for i in range(8):
            await self.post("start", spec("s%d" % i))
        self.assertIn("already runs 8 MCP servers", (await self.post("start", spec("s9"), expect=409))["error"])
        self.assertEqual((await self.post("stop", {"id": "s0"}))["stopped"], 1)
        self.assertEqual((await self.post("stop", {}))["stopped"], 7)

    async def test_servers_die_with_programd(self):
        pid = (await self.post("start", spec("r1")))["pid"]
        self.assertTrue(alive(pid))
        await self.shutdown()
        await gone(pid)


class RealBackendTests(HttpTests):
    """The control server's real programd client (unix socket, peer check) driving the MCP client:
    the path a stdio server takes in production."""

    async def test_endpoints(self):
        pass

    async def test_servers_die_with_programd(self):
        pass

    async def test_session_over_the_socket(self):
        from cybertron import mcp
        from cybertron.programd_client import ProgramdClient, ProgramdError

        programd = ProgramdClient(fake=False, peer_uid=lambda slug: os.getuid(), socket_path=lambda slug: str(self.cfg.socket_path))
        try:
            session = mcp.McpSession(mcp.StdioTransport(programd, "testprogram", "r5", {
                "command": sys.executable, "args": [MOCK, "--stdio", "--probe", "--crash-tool"], "env": {"A_VAR": "1"}}))
            self.assertEqual((await session.connect(10))["name"], "mock-mcp")
            self.assertEqual(len(await session.list_tools(10)), 6)
            text, err = mcp.format_result(await session.call_tool("echo", {"text": "over the socket"}, 10))
            self.assertEqual((text, err), ("over the socket [ping:ok roots:-32601]", False))
            big = mcp.format_result(await session.call_tool("big", {"chars": 2_000_000}, 20))[0]
            self.assertEqual(big.count("x"), 2_000_000)
            status = await programd.mcp_status("testprogram")
            self.assertEqual([(s["id"], s["alive"]) for s in status["servers"]], [("r5", True)])
            with self.assertRaises(mcp.McpError) as cm:
                await session.call_tool("crash", {}, 10)
            self.assertIn("exited", str(cm.exception))
            self.assertEqual(mcp.format_result(await session.call_tool("add", {"a": 2, "b": 2}, 10))[0], "4 [ping:ok roots:-32601]")
            with self.assertRaises(ProgramdError) as bad:
                await programd.mcp_start("testprogram", {"id": "x", "command": "no-such-command-anywhere-xyz"})
            self.assertEqual(bad.exception.status, 400)
            await session.close()
            self.assertEqual((await programd.mcp_status("testprogram"))["servers"], [])
            self.assertEqual((await programd.mcp_stop("testprogram"))["stopped"], 0)
        finally:
            await programd.close()


if __name__ == "__main__":
    unittest.main()
