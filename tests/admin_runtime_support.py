"""The whole server with the real Runtime, a fake grid and a scripted model on 127.0.0.1 (no test cases here)."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import test_runtime_support as S
from aiohttp.test_utils import TestClient, TestServer

from cybertron.app import create_app

H = {"X-Cybertron": "1"}
tool_call, wait_until = S.tool_call, S.wait_until


class RuntimeCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stub = await S.StubLLM().start()
        self.addAsyncCleanup(self.stub.close)
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-ad-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        web = self.tmp / "web"
        web.mkdir()
        (web / "index.html").write_text("<!doctype html><title>APP</title>", encoding="utf-8")
        self.app = create_app(data_dir=self.tmp / "data", web_dir=web, novnc_dir=self.tmp / "novnc", fake=True, auth_mode="none")
        self.ctx = self.app["ctx"]
        self.ctx.runtime.llm_backoff = 0.01
        self.admin = self.ctx.admin
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.provider = (await self.call("POST", "/api/providers", {
            "name": "Stub", "base_url": self.stub.base_url, "model": "stub-model"}, expect=201))["provider"]
        self.program = (await self.call("POST", "/api/programs", {"name": "Scout", "role": "Tester", "provider_id": self.provider["id"]},
                                        expect=201))["program"]
        self.pid = self.program["id"]
        self.url = "/api/programs/%d" % self.pid
        self.grid = self.ctx.programd.backend
        self.grid.desktop_up = None

    async def call(self, method, path, body=None, expect=200):
        resp = await self.client.request(method, path, headers=H, **({"json": body} if body is not None else {}))
        text = await resp.text()
        self.assertEqual(resp.status, expect, "%s %s -> %s" % (method, path, text[:400]))
        return await resp.json() if "json" in resp.headers.get("Content-Type", "") else text

    def state(self, pid=None):
        return self.ctx.runtime._states.get(pid or self.pid)

    async def quiet(self, pid=None):
        await wait_until(lambda: (s := self.state(pid)) is not None and s.run_id is None and not s.queue, 10)

    async def say(self, text="go", *script):
        self.stub.script += script
        await self.call("POST", self.url + "/messages", {"text": text})

    async def pending(self) -> dict:
        await wait_until(lambda: self.ctx.db.one("SELECT id FROM approvals WHERE status='pending'"), 10)
        return (await self.call("GET", "/api/state"))["pending_approvals"][0]

    def ran(self) -> list[str]:
        return [name for _, name, _ in self.grid.calls]

    async def last_run(self) -> dict:
        run = (await self.call("GET", "/api/admin/recorder/runs"))["runs"][0]
        return await self.call("GET", "/api/admin/recorder/runs/%d" % run["id"])
