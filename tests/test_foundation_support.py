"""Shared fixtures for the foundation tests (not a test module itself).

Builds the real aiohttp application with CYBERTRON_FAKE-style backends and a small fake Runtime
injected through ``create_app(runtime_factory=...)``.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for sub in ("server", "common"):
    p = str(ROOT / sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import aiohttp  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cybertron import serialize  # noqa: E402
from cybertron.api_util import maintenance  # noqa: E402
from cybertron.app import create_app  # noqa: E402

H = {"X-Cybertron": "1"}
PASSWORD = "correct horse battery"
TOKEN = "setup-token-for-tests"


class KillSwitchOn(RuntimeError):
    pass


class FakeRuntime:
    """Implements the Runtime interface of SPEC 4.6 with just enough behaviour for route tests."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.calls: list[tuple] = []
        self.started = False
        self.closed = False
        self.kill = False
        self.live: dict[int, dict] = {}
        self.busy: list[dict] = []      # what busy_programs answers
        self.queued: list[dict] = []    # what queued_programs answers
        self.asking: set[int] = set()   # the programs that wait for an answer
        self.fail: dict[str, Exception] = {}
        self.llm_texts: list = []

    def _note(self, name, *args):
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True

    def status(self, program_id):
        return dict(self.live.get(program_id, {"status": "idle", "status_detail": "", "control": "program"}))

    def busy_programs(self):
        return [dict(item) for item in self.busy]

    def queued_programs(self):
        return [dict(item) for item in self.queued]

    def pictures_changed(self, program_id):
        self._note("pictures_changed", program_id)

    def start_queued(self):
        self._note("start_queued")

    def held(self):
        updates = getattr(self.ctx, "updates", None)
        return (updates.hold() if updates is not None else "") or maintenance(self.ctx)

    def message_held(self, program_id, source="user"):
        return "" if program_id in self.asking else self.held()

    async def submit(self, program_id, text, source="user", *, llm_text=None):
        self._note("submit", program_id, text, source)
        self.llm_texts.append(llm_text)
        if self.kill:
            raise KillSwitchOn("kill switch is on")
        mid = self.ctx.db.x(
            "INSERT INTO messages(program_id, run_id, role, kind, content, reasoning, tool, source, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (program_id, 1, "user", "text", text, "", None, source, serialize.now_iso()),
        )
        row = self.ctx.db.one(f"SELECT {serialize.MESSAGE_COLUMNS} FROM messages WHERE id=?", (mid,))
        message = serialize.message(row)
        self.ctx.events.publish("message.created", {"message": message})
        return message

    async def stop(self, program_id):
        self._note("stop", program_id)

    async def set_paused(self, program_id, paused):
        self._note("set_paused", program_id, paused)

    async def set_control(self, program_id, holder):
        self._note("set_control", program_id, holder)
        self.live.setdefault(program_id, {"status": "idle", "status_detail": ""})["control"] = holder

    async def resolve_approval(self, approval_id, decision, always=False):
        self._note("resolve_approval", approval_id, decision, always)
        status = "approved" if decision == "approve" else "denied"
        self.ctx.db.x("UPDATE approvals SET status=? WHERE id=?", (status, approval_id))

    async def reset(self, program_id):
        self._note("reset", program_id)
        self.ctx.db.x("DELETE FROM messages WHERE program_id=?", (program_id,))

    async def set_kill(self, on):
        self._note("set_kill", on)
        self.kill = bool(on)

    async def program_deleted(self, program_id):
        self._note("program_deleted", program_id)

    async def test_provider(self, provider_row):
        self._note("test_provider", provider_row["id"])
        # The runtime gets the full row, including the key it needs to call the endpoint.
        return {"ok": True, "detail": "pong", "latency_ms": 12, "tools_ok": True,
                "leak": provider_row.get("api_key")}

    async def test_program_model(self, program_id):
        self._note("test_program_model", program_id)
        return {"ok": True, "tools_ok": True, "detail": "pong", "latency_ms": 12, "provider_id": 1,
                "provider_name": "DeepSeek", "model": "deepseek-chat", "override": False, "leak": "sk-secret-123"}

    async def list_models(self, provider_row):
        self._note("list_models", provider_row["id"])
        return ["model-a", "model-b"]

    async def run_routine(self, routine_id):
        self._note("run_routine", routine_id)


class Harness:
    """One running server + client. Use ``await Harness.start()`` and ``await h.close()``."""

    @classmethod
    async def start(cls, *, login: bool = True, fake: bool = True, auth_mode: str = "password",
                    **app_kwargs) -> "Harness":
        """``auth_mode="password"`` (the opt-in login) is what most of the suite exercises;
        ``auth_mode="none"`` is the default of the product (tests/test_auth_none.py)."""
        self = cls()
        self.auth_mode = auth_mode
        self.tmp = Path(tempfile.mkdtemp(prefix="ctt-"))
        self.data = self.tmp / "data"
        web = self.tmp / "web"
        (web / "js").mkdir(parents=True)
        (web / "css").mkdir()
        (web / "index.html").write_text("<!doctype html><title>APP</title>", encoding="utf-8")
        (web / "login.html").write_text("<!doctype html><title>LOGIN</title>", encoding="utf-8")
        (web / "js" / "app.js").write_text("export const x = 1;\n", encoding="utf-8")
        (web / "css" / "tron.css").write_text("body{}\n", encoding="utf-8")
        (web / ".secret").write_text("hidden", encoding="utf-8")
        novnc = self.tmp / "novnc"
        (novnc / "core").mkdir(parents=True)
        (novnc / "core" / "rfb.js").write_text("export default class RFB {}\n", encoding="utf-8")
        (self.tmp / "outside.txt").write_text("outside the web root", encoding="utf-8")
        token_file = self.tmp / "setup-token"
        token_file.write_text(TOKEN + "\n", encoding="utf-8")
        self.app = create_app(
            data_dir=self.data, web_dir=web, novnc_dir=novnc, fake=fake,
            runtime_factory=FakeRuntime, setup_token_file=token_file, auth_mode=auth_mode, **app_kwargs,
        )
        self.ctx = self.app["ctx"]
        self.runtime: FakeRuntime = self.ctx.runtime
        self.client = TestClient(TestServer(self.app), cookie_jar=aiohttp.CookieJar(unsafe=True))
        await self.client.start_server()
        if login and auth_mode == "password":
            await self.setup_and_login()
        return self

    async def setup_and_login(self) -> None:
        resp = await self.client.post("/api/setup", json={"token": TOKEN, "password": PASSWORD})
        assert resp.status == 200, await resp.text()

    async def close(self) -> None:
        await self.client.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def call(self, method: str, path: str, body=None, *, headers=None, expect: int | None = 200):
        """JSON request with the CSRF header; returns the decoded body."""
        kwargs = {"headers": H if headers is None else headers}
        if body is not None:
            kwargs["json"] = body
        resp = await self.client.request(method, path, **kwargs)
        text = await resp.text()
        if expect is not None:
            assert resp.status == expect, f"{method} {path} -> {resp.status} (wanted {expect}): {text[:400]}"
        try:
            import json
            return json.loads(text)
        except ValueError:
            return text

    async def make_provider(self, **over) -> dict:
        body = {"name": "DeepSeek", "base_url": "https://api.deepseek.com/v1/", "model": "deepseek-chat",
                "api_key": "sk-secret-123"}
        body.update(over)
        return (await self.call("POST", "/api/providers", body, expect=201))["provider"]

    async def make_program(self, name="Scout", **over) -> dict:
        body = {"name": name, "role": "Research analyst"}
        body.update(over)
        return (await self.call("POST", "/api/programs", body, expect=201))["program"]
