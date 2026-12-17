"""The real Runtime inside the real control server (fake gridctl/programd), driven over HTTP against
the stub LLM. Skipped when the foundation half of the server is not importable."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402

try:
    import aiohttp
    from aiohttp.test_utils import TestClient, TestServer
    from cybertron.app import create_app
    from cybertron.runtime import Runtime
    HAVE_APP = True
    WHY = ""
except Exception as exc:        # pragma: no cover - foundation not built yet
    HAVE_APP = False
    WHY = "control server not importable: %s" % exc

H = {"X-Cybertron": "1"}
TOKEN = "integration-setup-token"


@unittest.skipUnless(HAVE_APP, WHY)
class ServerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stub = await S.StubLLM().start()
        self.addAsyncCleanup(self.stub.close)
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-rt-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        web = self.tmp / "web"
        web.mkdir()
        (web / "index.html").write_text("<!doctype html><title>APP</title>", encoding="utf-8")
        (web / "login.html").write_text("<!doctype html><title>LOGIN</title>", encoding="utf-8")
        token_file = self.tmp / "setup-token"
        token_file.write_text(TOKEN + "\n", encoding="utf-8")
        self.app = create_app(data_dir=self.tmp / "data", web_dir=web, novnc_dir=self.tmp / "novnc", fake=True,
                              setup_token_file=token_file, auth_mode="password")
        self.ctx = self.app["ctx"]
        self.assertIsInstance(self.ctx.runtime, Runtime)
        self.ctx.runtime.llm_backoff = 0.01
        self.client = TestClient(TestServer(self.app), cookie_jar=aiohttp.CookieJar(unsafe=True))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        # A key-bound session, as the web UI uses: the cookie alone must not be enough.
        self.headers = dict(H)
        reply = await self.call("POST", "/api/setup", {"token": TOKEN, "password": "correct horse battery",
                                                       "session_key": True})
        self.assertTrue(reply.get("session_key"))
        resp = await self.client.get("/api/state")
        self.assertEqual(resp.status, 401)
        self.headers["X-Cybertron-Key"] = reply["session_key"]
        self.assertTrue((await self.call("GET", "/api/auth"))["authenticated"])
        self.provider = (await self.call("POST", "/api/providers", {
            "name": "Stub", "base_url": self.stub.base_url, "model": "stub-model", "api_key": "sk-test"},
            expect=201))["provider"]
        self.program = (await self.call("POST", "/api/programs", {"name": "Scout", "role": "Tester",
                                                          "provider_id": self.provider["id"]}, expect=201))["program"]
        self.url = "/api/programs/%d" % self.program["id"]

    async def call(self, method, path, body=None, expect=200):
        kwargs = {"headers": getattr(self, "headers", H)}
        if body is not None:
            kwargs["json"] = body
        resp = await self.client.request(method, path, **kwargs)
        text = await resp.text()
        self.assertEqual(resp.status, expect, "%s %s -> %s" % (method, path, text[:400]))
        return await resp.json() if "json" in resp.headers.get("Content-Type", "") else text

    async def program_status(self):
        return (await self.call("GET", self.url))["program"]["status"]

    async def quiet(self):
        rt = self.ctx.runtime

        def done():
            state = rt._states.get(self.program["id"])
            return state is not None and state.run_id is None and not state.queue
        await S.wait_until(done, 10)

    async def test_chat_run_with_tools_over_http(self):
        self.stub.script += [
            {"reasoning": "Check the shell.", "content": "Looking.",
             "tool_calls": [S.tool_call("shell_exec", {"command": "echo hi"}, "c1"),
                            S.tool_call("memory_write", {"content": "The user says hi a lot."}, "c2"),
                            S.tool_call("desktop_screenshot", {}, "c3")]},
            {"content": "Done — it printed hi."},
        ]
        posted = await self.call("POST", self.url + "/messages", {"text": "say hi"})
        self.assertEqual(posted["message"]["content"], "say hi")
        await self.quiet()

        listing = await self.call("GET", self.url + "/messages")
        messages = listing["messages"]
        self.assertEqual([(m["role"], m["kind"]) for m in messages],
                         [("user", "text"), ("assistant", "text"), ("tool", "tool_call"), ("tool", "tool_call"),
                          ("tool", "tool_call"), ("assistant", "text")])
        self.assertEqual((messages[1]["content"], messages[1]["reasoning"]), ("Looking.", "Check the shell."))
        self.assertEqual([m["tool"]["status"] for m in messages[2:5]], ["ok", "ok", "ok"])
        self.assertEqual(messages[-1]["content"], "Done — it printed hi.")
        self.assertFalse(any(m["streaming"] for m in messages))

        # The system prompt was built from the real brain store (IDENTITY seeded at creation).
        system = self.stub.requests[0]["messages"][0]["content"]
        self.assertIn("You are **Scout**", system)
        self.assertIn('name="IDENTITY.md"', system)
        # memory_write went through the real BrainStore and shows up in the next conversation.
        memory = await self.call("GET", self.url + "/brain/MEMORY.md")
        self.assertIn("The user says hi a lot.", memory["content"])
        self.stub.script.append({"content": "hello again"})
        await self.call("POST", self.url + "/messages", {"text": "again"})
        await self.quiet()
        self.assertIn("The user says hi a lot.", self.stub.requests[-1]["messages"][0]["content"])

        # Screenshot image is served for the tool card that has one.
        shot = next(m for m in messages if m["tool"] and m["tool"]["name"] == "desktop_screenshot")
        if shot["tool"]["has_image"]:
            # An <img> cannot send the key header: it uses a one-time ticket (and only once).
            path = "%s/messages/%d/image" % (self.url, shot["id"])
            self.assertEqual((await self.client.get(path)).status, 401)
            ticket = (await self.call("POST", "/api/ticket", {"path": path}))["ticket"]
            resp = await self.client.get(path, params={"ticket": ticket})
            self.assertEqual(resp.status, 200)
            self.assertEqual((await self.client.get(path, params={"ticket": ticket})).status, 401)
            self.assertTrue((await resp.read()).startswith(b"\x89PNG"))

        program = (await self.call("GET", self.url))["program"]
        self.assertEqual((program["status"], program["control"]), ("idle", "program"))
        self.assertEqual(program["last_message"], "hello again")
        audit = await self.call("GET", "/api/audit?limit=200")
        self.assertIn("tool.shell_exec", [e["action"] for e in audit["entries"]])

    async def test_approvals_control_and_kill_over_http(self):
        await self.call("PUT", self.url, {"approval_mode": "ask"})
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "make deploy"}, "c1")]},
                             {"tool_calls": [S.tool_call("browser_click", {"ref": 2}, "c2")]},
                             {"content": "deployed"}]
        await self.call("POST", self.url + "/messages", {"text": "deploy"})

        async def pending():
            return (await self.call("GET", "/api/approvals"))["approvals"]

        await S.wait_until(lambda: self.ctx.runtime.status(self.program["id"])["status"] == "waiting_approval")
        self.assertEqual(await self.program_status(), "waiting_approval")
        (approval,) = await pending()
        self.assertEqual((approval["tool"], approval["args"]), ("shell_exec", {"command": "make deploy"}))
        state = await self.call("GET", "/api/state")
        self.assertEqual([a["id"] for a in state["pending_approvals"]], [approval["id"]])
        out = await self.call("POST", "/api/approvals/%d" % approval["id"], {"decision": "approve", "always": True})
        self.assertEqual(out["approval"]["status"], "approved")

        # Second tool is a screen tool: take control first, approve, and it is refused.
        await S.wait_until(lambda: len(self.stub.requests) == 2)
        await S.wait_until(lambda: self.ctx.runtime.status(self.program["id"])["status"] == "waiting_approval")
        await self.call("POST", self.url + "/control", {"holder": "user"})
        self.assertEqual((await self.call("GET", self.url))["program"]["control"], "user")
        (second,) = await pending()
        await self.call("POST", "/api/approvals/%d" % second["id"], {"decision": "approve"})
        await self.quiet()
        self.assertEqual((await self.call("GET", self.url))["program"]["allowed_tools"], ["shell_exec"])
        results = [m["content"] for m in self.stub.requests[-1]["messages"] if m["role"] == "tool"]
        self.assertTrue(results[-1].startswith("A human has control of the desktop"))
        await self.call("POST", self.url + "/control", {"holder": "program"})
        await self.call("POST", "/api/approvals/%d" % second["id"], {"decision": "approve"}, expect=409)

        # Kill switch: running work stops and new work is refused with 409.
        import asyncio
        hold = asyncio.Event()
        self.stub.script.append({"content": "never mind", "hold": hold})
        await self.call("POST", self.url + "/messages", {"text": "long job"})
        await S.wait_until(lambda: len(self.stub.requests) == 4)
        await self.call("POST", "/api/kill", {"on": True})
        hold.set()
        self.assertEqual(await self.program_status(), "idle")
        await self.call("POST", self.url + "/messages", {"text": "more"}, expect=409)
        await self.call("POST", "/api/kill", {"on": False})
        self.stub.script.append({"content": "alive"})
        await self.call("POST", self.url + "/messages", {"text": "hello?"})
        await self.quiet()
        self.assertEqual((await self.call("GET", self.url + "/messages"))["messages"][-1]["content"], "alive")

    async def test_stop_pause_reset_and_provider_routes(self):
        import asyncio
        hold = asyncio.Event()
        self.stub.script.append({"content": "thinking for a long time", "hold": hold})
        await self.call("POST", self.url + "/messages", {"text": "go"})
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        self.assertEqual(await self.program_status(), "working")
        await self.call("POST", self.url + "/stop")
        hold.set()
        self.assertEqual(await self.program_status(), "idle")

        await self.call("POST", self.url + "/pause")
        self.assertEqual(await self.program_status(), "paused")
        await self.call("POST", self.url + "/messages", {"text": "queued while paused"})
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.stub.requests), 1)
        self.stub.script.append({"content": "resumed"})
        await self.call("POST", self.url + "/resume")
        await self.quiet()
        self.assertEqual(len(self.stub.requests), 2)

        await self.call("POST", self.url + "/reset")
        self.assertEqual((await self.call("GET", self.url + "/messages"))["messages"], [])

        self.stub.script += [{"content": "pong"}, {"tool_calls": [S.tool_call("ping", {"value": "ok"})]}]
        test = await self.call("POST", "/api/providers/%d/test" % self.provider["id"])
        self.assertEqual((test["ok"], test["tools_ok"], test["detail"]), (True, True, "pong"))
        models = await self.call("GET", "/api/providers/%d/models" % self.provider["id"])
        self.assertEqual(models["models"], ["alpha", "stub-model"])

    async def test_routine_run_now_over_http(self):
        created = await self.call("POST", self.url + "/routines",
                                  {"name": "Morning scan", "schedule": "0 9 * * 1-5", "prompt": "Scan.", "enabled": True},
                                  expect=201)
        routine = created["routine"]
        self.assertIsNotNone(routine["next_run_at"])
        await self.call("POST", self.url + "/routines", {"name": "Bad", "schedule": "61 * * * *", "prompt": "x"}, expect=400)
        self.stub.script.append({"content": "Scanned."})
        await self.call("POST", "/api/routines/%d/run" % routine["id"])
        await self.quiet()
        self.assertIn('[Scheduled routine "Morning scan"', self.stub.requests[0]["messages"][1]["content"])
        listing = (await self.call("GET", self.url + "/routines"))["routines"]
        self.assertEqual(listing[0]["last_status"], "ok")
        messages = (await self.call("GET", self.url + "/messages"))["messages"]
        self.assertEqual((messages[0]["source"], messages[0]["content"]), ("routine", "Scan."))


if __name__ == "__main__":
    unittest.main()
