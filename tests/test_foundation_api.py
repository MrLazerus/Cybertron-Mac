"""Foundation HTTP tests: the real aiohttp app with fake gridctl/programd and a fake Runtime."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import H, PASSWORD, TOKEN, Harness  # noqa: E402

import aiohttp  # noqa: E402
from aiohttp import StreamReader  # noqa: E402

from cybertron import vnc  # noqa: E402
from cybertron.programd_client import ProgramdError  # noqa: E402


class ApiCase(unittest.IsolatedAsyncioTestCase):
    login = True

    async def asyncSetUp(self):
        self.h = await Harness.start(login=self.login)
        self.c = self.h.client
        self.call = self.h.call

    async def asyncTearDown(self):
        await self.h.close()


class AuthTests(ApiCase):
    login = False

    async def test_setup_login_logout_flow(self):
        self.assertEqual(await self.call("GET", "/api/auth"), {"setup_required": True, "authenticated": False, "auth": "password"})
        await self.call("GET", "/api/state", expect=401)
        await self.call("POST", "/api/login", {"password": PASSWORD}, expect=409)       # nothing to log in to yet
        await self.call("POST", "/api/setup", {"token": "wrong", "password": PASSWORD}, expect=403)
        await self.call("POST", "/api/setup", {"token": TOKEN, "password": "short"}, expect=400)
        resp = await self.c.post("/api/setup", json={"token": TOKEN, "password": PASSWORD})
        self.assertEqual(resp.status, 200)
        cookie = resp.headers["Set-Cookie"]
        self.assertIn("cybertron_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Max-Age=2592000", cookie)
        self.assertEqual(await self.call("GET", "/api/auth"), {"setup_required": False, "authenticated": True, "auth": "password"})
        await self.call("POST", "/api/setup", {"token": TOKEN, "password": PASSWORD}, expect=409)
        await self.call("GET", "/api/state")

        # stored hashed: neither the password nor the raw token is in the database
        token = resp.cookies["cybertron_session"].value
        db = self.h.ctx.db
        self.assertTrue(db.get_setting("admin_pw").startswith("scrypt$"))
        self.assertEqual(len(db.q("SELECT * FROM sessions")), 1)
        self.assertNotIn(token, json.dumps(db.q("SELECT * FROM sessions")))

        await self.call("POST", "/api/logout")
        self.assertEqual(db.q("SELECT * FROM sessions"), [])
        await self.call("GET", "/api/state", expect=401)
        await self.call("POST", "/api/login", {"password": "nope nope nope"}, expect=401)
        await self.call("POST", "/api/login", {"password": PASSWORD})
        await self.call("GET", "/api/state")

    async def test_forged_or_expired_session_is_refused(self):
        await self.h.setup_and_login()
        self.c.session.cookie_jar.clear()
        resp = await self.c.get("/api/state", headers={"Cookie": "cybertron_session=forged-token"})
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Not authenticated"})
        await self.call("POST", "/api/login", {"password": PASSWORD})
        self.h.ctx.db.x("UPDATE sessions SET expires_at='2000-01-01T00:00:00Z'")
        await self.call("GET", "/api/state", expect=401)

    async def test_login_rate_limit(self):
        await self.h.setup_and_login()
        await self.call("POST", "/api/logout")
        for _ in range(5):
            await self.call("POST", "/api/login", {"password": "wrong password"}, expect=401)
        resp = await self.c.post("/api/login", json={"password": PASSWORD})
        self.assertEqual(resp.status, 429)
        self.assertIn("Retry-After", resp.headers)
        self.h.ctx.auth.limiter.reset("127.0.0.1")
        await self.call("POST", "/api/login", {"password": PASSWORD})

    async def test_csrf_header_and_origin(self):
        await self.h.setup_and_login()
        await self.call("POST", "/api/kill", {"on": False}, headers={}, expect=403)             # no X-Cybertron
        await self.call("POST", "/api/kill", {"on": False}, headers={**H, "Origin": "https://evil.example"}, expect=403)
        await self.call("POST", "/api/kill", {"on": False}, headers={**H, "Origin": "null"}, expect=403)
        host = f"{self.c.host}:{self.c.port}"
        await self.call("POST", "/api/kill", {"on": False}, headers={**H, "Origin": f"http://{host}"})
        await self.call("POST", "/api/login", {"password": PASSWORD}, headers={"Origin": "https://evil.example"}, expect=403)
        await self.call("POST", "/api/logout", headers={}, expect=403)
        await self.call("GET", "/api/state", headers={})                                        # reads need no header
        self.assertEqual(self.h.runtime.calls, [("set_kill", False)])

    async def test_change_password(self):
        await self.h.setup_and_login()
        await self.call("POST", "/api/password", {"current": "wrong", "password": "new password 1"}, expect=403)
        await self.call("POST", "/api/password", {"current": PASSWORD, "password": "new password 1"})
        await self.call("GET", "/api/state")                       # this session was re-issued
        await self.call("POST", "/api/logout")
        await self.call("POST", "/api/login", {"password": PASSWORD}, expect=401)
        await self.call("POST", "/api/login", {"password": "new password 1"})

    async def test_bad_bodies(self):
        await self.h.setup_and_login()
        for raw in (b"", b"{not json", b"[1,2]", b"\xff\xfe"):
            resp = await self.c.post("/api/kill", data=raw, headers=H)
            self.assertEqual(resp.status, 400, raw)
            self.assertIn("error", await resp.json())
        resp = await self.c.post("/api/kill", data=b"x" * (5 * 1024 * 1024), headers=H)
        self.assertEqual(resp.status, 413)
        await self.call("GET", "/api/nope", expect=404)
        await self.call("DELETE", "/api/state", expect=405)


class StaticTests(ApiCase):
    login = False

    async def test_index_depends_on_auth_and_headers_are_set(self):
        resp = await self.c.get("/")
        self.assertIn("LOGIN", await resp.text())
        csp = resp.headers["Content-Security-Policy"]
        for part in ("default-src 'self'", "img-src 'self' data: blob:", "connect-src 'self';",
                     "frame-ancestors 'none'"):
            self.assertIn(part, csp)
        for scheme in (" ws:", " wss:", " http:", " https:", " *"):      # no host-wide scheme sources
            self.assertNotIn(scheme, csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        self.assertIn("LOGIN", await (await self.c.get("/index.html")).text())
        await self.h.setup_and_login()
        self.assertIn("APP", await (await self.c.get("/")).text())
        api = await self.c.get("/api/auth")
        self.assertEqual(api.headers["Cache-Control"], "no-store")
        self.assertIn("Content-Security-Policy", api.headers)

    async def test_static_files_and_traversal(self):
        js = await self.c.get("/js/app.js")
        self.assertEqual(js.status, 200)
        self.assertTrue(js.headers["Content-Type"].startswith("text/javascript"))
        css = await self.c.get("/css/tron.css")
        self.assertTrue(css.headers["Content-Type"].startswith("text/css"))
        rfb = await self.c.get("/novnc/core/rfb.js")
        self.assertEqual(rfb.status, 200)
        self.assertTrue(rfb.headers["Content-Type"].startswith("text/javascript"))
        import yarl
        for path in ("/../outside.txt", "/js/../../outside.txt", "/%2e%2e/outside.txt", "/js/%2e%2e%2f%2e%2e%2foutside.txt",
                     "/..%2foutside.txt", "/novnc/../outside.txt", "/novnc/%2e%2e/%2e%2e/outside.txt",
                     "/.secret", "/js", "/missing.js", "/novnc/core/../../outside.txt", "/js/app.js%00.html"):
            resp = await self.c.get(yarl.URL(path, encoded=True))
            body = await resp.text()
            self.assertNotIn("outside the web root", body, path)
            self.assertNotIn("hidden", body, path)
            self.assertIn(resp.status, (400, 404), path)


class ProviderTests(ApiCase):
    async def test_crud_and_key_is_write_only(self):
        p = await self.h.make_provider()
        self.assertEqual(p["base_url"], "https://api.deepseek.com/v1")
        self.assertEqual((p["has_key"], p["is_default"], p["verify_tls"], p["context_tokens"]), (True, True, True, 64000))
        self.assertNotIn("api_key", p)
        p2 = await self.h.make_provider(name="Local", base_url="http://10.0.0.5:8000/v1", model="qwen", api_key="",
                                        headers={"X-Team": "a"}, extra_body={"top_k": 5}, temperature=0.3, vision=True)
        self.assertEqual((p2["has_key"], p2["is_default"], p2["vision"], p2["temperature"]), (False, False, True, 0.3))

        listing = await self.call("GET", "/api/providers")
        state = await self.call("GET", "/api/state")
        for blob in (listing, state):
            self.assertNotIn("sk-secret-123", json.dumps(blob))
            self.assertNotIn("api_key", json.dumps(blob))

        # empty key keeps, null clears, new value replaces
        out = await self.call("PUT", f"/api/providers/{p['id']}", {"name": "DS", "api_key": ""})
        self.assertEqual((out["provider"]["name"], out["has_key"]), ("DS", True))
        self.assertEqual(self.h.ctx.db.one("SELECT api_key FROM providers WHERE id=?", (p["id"],))["api_key"], "sk-secret-123")
        out = await self.call("PUT", f"/api/providers/{p['id']}", {"api_key": None})
        self.assertFalse(out["has_key"])
        out = await self.call("PUT", f"/api/providers/{p['id']}", {"api_key": "sk-new"})
        self.assertTrue(out["has_key"])

        # exactly one default at all times
        await self.call("PUT", f"/api/providers/{p2['id']}", {"is_default": True})
        flags = {x["id"]: x["is_default"] for x in (await self.call("GET", "/api/providers"))["providers"]}
        self.assertEqual(flags, {p["id"]: False, p2["id"]: True})
        program = await self.h.make_program(provider_id=p2["id"])
        await self.call("DELETE", f"/api/providers/{p2['id']}")
        flags = {x["id"]: x["is_default"] for x in (await self.call("GET", "/api/providers"))["providers"]}
        self.assertEqual(flags, {p["id"]: True})
        self.assertIsNone((await self.call("GET", f"/api/programs/{program['id']}"))["provider_id"])
        await self.call("DELETE", f"/api/providers/{p2['id']}", expect=404)

    async def test_validation(self):
        base = {"name": "P", "base_url": "https://x.example/v1", "model": "m"}
        for over in ({"base_url": "ftp://x"}, {"base_url": "https://user:pw@x.example/v1"}, {"name": ""},
                     {"model": ""}, {"headers": {"Bad Header": "x"}}, {"headers": {"X-A": "a\r\nInjected: 1"}},
                     {"temperature": 9}, {"context_tokens": "big"}, {"extra_body": [1]}, {"verify_tls": "no"}):
            await self.call("POST", "/api/providers", {**base, **over}, expect=400)
        self.assertEqual((await self.call("GET", "/api/providers"))["providers"], [])

    async def test_test_and_models_delegate_to_runtime(self):
        p = await self.h.make_provider()
        out = await self.call("POST", f"/api/providers/{p['id']}/test")
        self.assertEqual(out, {"ok": True, "detail": "pong", "latency_ms": 12, "tools_ok": True})
        self.assertEqual(await self.call("GET", f"/api/providers/{p['id']}/models"), {"models": ["model-a", "model-b"]})
        self.h.runtime.fail["list_models"] = ConnectionError("down")
        self.assertEqual(await self.call("GET", f"/api/providers/{p['id']}/models"), {"models": []})
        self.h.runtime.fail["test_provider"] = RuntimeError("endpoint unreachable")
        out = await self.call("POST", f"/api/providers/{p['id']}/test")
        self.assertEqual((out["ok"], out["detail"]), (False, "endpoint unreachable"))
        await self.call("POST", "/api/providers/999/test", expect=404)


class ProgramTests(ApiCase):
    async def test_create_allocates_slug_display_desktop_and_brain(self):
        sub = self.h.ctx.events.subscribe()
        program = await self.h.make_program("Scout", color="orange", identity=None)
        self.assertEqual((program["slug"], program["display"], program["color"]), ("scout", 10, "orange"))
        self.assertEqual((program["approval_mode"], program["allow_sudo"], program["allow_internet"], program["max_steps"]),
                         ("auto", False, True, 80))
        self.assertEqual((program["control"], program["paused"], program["allowed_tools"], program["model"]), ("program", False, [], None))
        self.assertIn(program["status"], ("starting", "idle"))
        self.assertIn(("program-create", "scout", "10"), self.h.ctx.gridctl.backend.calls)
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        self.assertTrue(any(f.startswith(b"event: program.updated\n") and b'"slug":"scout"' in f for f in frames))

        b2 = await self.h.make_program("Scout")
        b3 = await self.h.make_program("scout!")
        self.assertEqual([(b["slug"], b["display"]) for b in (b2, b3)], [("scout-2", 11), ("scout-3", 12)])

        brain = await self.call("GET", f"/api/programs/{program['id']}/brain")
        self.assertEqual([f["name"] for f in brain["files"]], ["IDENTITY.md", "MEMORY.md"])
        ident = await self.call("GET", f"/api/programs/{program['id']}/brain/IDENTITY.md")
        self.assertIn("Scout", ident["content"])
        self.assertIn("Research analyst", ident["content"])

        custom = await self.h.make_program("Custom", identity="# I am custom\n")
        ident = await self.call("GET", f"/api/programs/{custom['id']}/brain/IDENTITY.md")
        self.assertEqual(ident["content"], "# I am custom\n")

        fresh = await self.call("GET", f"/api/programs/{program['id']}")
        self.assertEqual((fresh["status"], fresh["desktop"], fresh["program"]["slug"]), ("idle", "running", "scout"))
        # a deleted display number is reused
        await self.call("DELETE", f"/api/programs/{b2['id']}")
        self.assertEqual((await self.h.make_program("Again"))["display"], 11)

    async def test_create_validation_and_gridctl_failure_rolls_back(self):
        for body in ({}, {"name": ""}, {"name": "x" * 61}, {"name": "A", "color": "pink"},
                     {"name": "A", "approval_mode": "yolo"}, {"name": "A", "provider_id": 42}, {"name": "A", "identity": 5}):
            await self.call("POST", "/api/programs", body, expect=400)
        self.h.ctx.gridctl.backend.fail["program-create"] = "useradd exploded"
        out = await self.call("POST", "/api/programs", {"name": "Doomed"}, expect=502)
        self.assertIn("useradd exploded", out["error"])
        self.assertEqual((await self.call("GET", "/api/programs"))["programs"], [])
        self.assertEqual(self.h.ctx.db.q("SELECT * FROM programs"), [])

    async def test_update_fields_and_privileges_go_through_gridctl(self):
        p = await self.h.make_provider()
        program = await self.h.make_program()
        calls = self.h.ctx.gridctl.backend.calls
        out = await self.call("PUT", f"/api/programs/{program['id']}", {
            "name": "Scout Prime", "role": "Lead", "color": "green", "provider_id": p["id"], "model": "deepseek-reasoner",
            "approval_mode": "ask", "allowed_tools": ["shell_exec", "shell_exec", "file_write"], "max_steps": 20,
            "allow_sudo": True, "allow_internet": False, "slug": "hacked", "display": 99, "status": "working"})
        self.assertEqual((out["name"], out["role"], out["color"], out["provider_id"], out["model"]),
                         ("Scout Prime", "Lead", "green", p["id"], "deepseek-reasoner"))
        self.assertEqual((out["approval_mode"], out["allowed_tools"], out["max_steps"]), ("ask", ["shell_exec", "file_write"], 20))
        self.assertEqual((out["allow_sudo"], out["allow_internet"]), (True, False))
        self.assertEqual((out["slug"], out["display"]), ("scout", 10))            # immutable
        self.assertIn(("program-sudo", "scout", "on"), calls)
        self.assertIn(("program-internet", "scout", "off"), calls)
        n = len(calls)
        await self.call("PUT", f"/api/programs/{program['id']}", {"allow_sudo": True, "model": ""})   # unchanged -> no call
        self.assertEqual([c for c in calls[n:] if c[0] in ("program-sudo", "program-internet")], [])
        self.assertIsNone((await self.call("GET", f"/api/programs/{program['id']}"))["model"])

        self.h.ctx.gridctl.backend.fail["program-sudo"] = "sudoers locked"
        await self.call("PUT", f"/api/programs/{program['id']}", {"allow_sudo": False}, expect=502)
        self.assertTrue((await self.call("GET", f"/api/programs/{program['id']}"))["allow_sudo"])   # row unchanged
        for body in ({"color": "x"}, {"max_steps": 0}, {"allowed_tools": "shell"}, {"allowed_tools": ["a b"]},
                     {"allow_sudo": "yes"}, {"provider_id": 999}, {"name": ""}):
            await self.call("PUT", f"/api/programs/{program['id']}", body, expect=400)
        await self.call("PUT", "/api/programs/999", {"name": "x"}, expect=404)
        actions = [e["action"] for e in (await self.call("GET", "/api/audit"))["entries"]]
        for wanted in ("program.create", "program.update", "program.allow_sudo", "program.allow_internet"):
            self.assertIn(wanted, actions)

    async def test_delete_removes_everything(self):
        program = await self.h.make_program()
        bid = program["id"]
        await self.call("POST", f"/api/programs/{bid}/messages", {"text": "hello"})
        await self.call("PUT", f"/api/programs/{bid}/resources", {"resources": [{"name": "r", "kind": "note"}]})
        await self.call("POST", f"/api/programs/{bid}/routines", {"name": "r", "schedule": "every 30m", "prompt": "go"}, expect=201)
        brain_dir = self.h.data / "programs" / "scout"
        self.assertTrue(brain_dir.is_dir())
        sub = self.h.ctx.events.subscribe()
        await self.call("DELETE", f"/api/programs/{bid}")
        self.assertIn(("program_deleted", bid), self.h.runtime.calls)
        self.assertIn(("program-delete", "scout"), self.h.ctx.gridctl.backend.calls)
        self.assertFalse(brain_dir.exists())
        db = self.h.ctx.db
        for table in ("programs", "messages", "resources", "routines", "brain_meta"):
            col = "id" if table == "programs" else "program_id"
            self.assertEqual(db.q(f"SELECT * FROM {table} WHERE {col}=?", (bid,)), [], table)
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        self.assertIn(b'event: program.deleted\ndata: {"id":%d}\n\n' % bid, frames)
        await self.call("GET", f"/api/programs/{bid}", expect=404)
        await self.call("DELETE", f"/api/programs/{bid}", expect=404)

    async def test_delete_keeps_program_when_gridctl_fails(self):
        program = await self.h.make_program()
        self.h.ctx.gridctl.backend.fail["program-delete"] = "userdel busy"
        await self.call("DELETE", f"/api/programs/{program['id']}", expect=502)
        await self.call("GET", f"/api/programs/{program['id']}")
        self.h.ctx.gridctl.backend.fail.clear()
        await self.call("DELETE", f"/api/programs/{program['id']}")

    async def test_desktop_actions_status_and_screenshot(self):
        program = await self.h.make_program()
        bid = program["id"]
        shot = await self.c.get(f"/api/programs/{bid}/screenshot")
        self.assertEqual((shot.status, shot.headers["Content-Type"]), (200, "image/png"))
        first = await shot.read()
        self.assertEqual(first[:4], b"\x89PNG")
        # served from the 2 s cache: programd is not asked again
        self.h.ctx.programd.backend.down.add("scout")
        again = await self.c.get(f"/api/programs/{bid}/screenshot")
        self.assertEqual(await again.read(), first)
        self.h.ctx.programd.backend.down.clear()

        out = await self.call("POST", f"/api/programs/{bid}/desktop", {"action": "stop"})
        self.assertEqual((out["program"]["desktop"], out["program"]["status"]), ("stopped", "offline"))
        self.assertIn(("stop", bid), self.h.runtime.calls)
        self.assertIn(("desktop-stop", "scout"), self.h.ctx.gridctl.backend.calls)
        await self.call("GET", f"/api/programs/{bid}/screenshot", expect=503)
        await self.call("GET", f"/api/programs/{bid}/files", expect=503)
        self.assertEqual((await self.call("GET", f"/api/programs/{bid}"))["desktop"], "stopped")

        out = await self.call("POST", f"/api/programs/{bid}/desktop", {"action": "start"})
        self.assertEqual(out["program"]["desktop"], "starting")
        await self.h.ctx.programs.refresh("scout", force=True)
        self.assertEqual((await self.call("GET", f"/api/programs/{bid}"))["desktop"], "running")
        await self.call("POST", f"/api/programs/{bid}/desktop", {"action": "restart"})
        self.assertIn(("desktop-restart", "scout"), self.h.ctx.gridctl.backend.calls)
        await self.call("POST", f"/api/programs/{bid}/desktop", {"action": "explode"}, expect=400)

        # failed unit -> error status with detail
        self.h.ctx.gridctl.backend.programs["scout"].update(desktop="failed", programd="inactive")
        await self.h.ctx.programs.refresh("scout", force=True)
        got = await self.call("GET", f"/api/programs/{bid}")
        self.assertEqual((got["desktop"], got["status"]), ("failed", "error"))
        self.assertTrue(got["status_detail"])

    async def test_live_status_comes_from_runtime(self):
        program = await self.h.make_program()
        bid = program["id"]
        await self.h.ctx.programs.refresh("scout", force=True)
        self.h.runtime.live[bid] = {"status": "working", "status_detail": "shell_exec", "control": "program"}
        got = await self.call("GET", f"/api/programs/{bid}")
        self.assertEqual((got["status"], got["status_detail"]), ("working", "shell_exec"))
        del self.h.runtime.live[bid]
        out = await self.call("POST", f"/api/programs/{bid}/control", {"holder": "user"})
        self.assertEqual(out["program"]["control"], "user")
        self.assertIn(("set_control", bid, "user"), self.h.runtime.calls)
        await self.call("POST", f"/api/programs/{bid}/control", {"holder": "root"}, expect=400)
        out = await self.call("POST", f"/api/programs/{bid}/pause")
        self.assertEqual((out["program"]["paused"], out["program"]["status"]), (True, "paused"))
        out = await self.call("POST", f"/api/programs/{bid}/resume")
        self.assertEqual((out["program"]["paused"], out["program"]["status"]), (False, "idle"))
        await self.call("POST", f"/api/programs/{bid}/stop")
        await self.call("POST", f"/api/programs/{bid}/reset")
        names = [c[0] for c in self.h.runtime.calls]
        for wanted in ("set_paused", "stop", "reset"):
            self.assertIn(wanted, names)
        # sync accessors used by the runtime
        self.assertEqual(self.h.ctx.programs.get(bid)["slug"], "scout")
        self.assertIsNone(self.h.ctx.programs.get(12345))
        self.assertIsNone(await self.h.ctx.programs.publish(bid))


class ChatTests(ApiCase):
    async def test_messages_pagination_submit_kill_and_image(self):
        program = await self.h.make_program()
        bid = program["id"]
        await self.call("POST", f"/api/programs/{bid}/messages", {"text": ""}, expect=400)
        await self.call("POST", f"/api/programs/{bid}/messages", {}, expect=400)
        await self.call("POST", "/api/programs/999/messages", {"text": "x"}, expect=404)
        ids = []
        for i in range(5):
            out = await self.call("POST", f"/api/programs/{bid}/messages", {"text": f"msg {i}"})
            self.assertEqual((out["message"]["content"], out["message"]["role"]), (f"msg {i}", "user"))
            ids.append(out["message"]["id"])
        self.assertIn(("submit", bid, "msg 0", "user"), self.h.runtime.calls)
        page = await self.call("GET", f"/api/programs/{bid}/messages?limit=2")
        self.assertEqual(([m["id"] for m in page["messages"]], page["has_more"]), (ids[3:], True))
        page = await self.call("GET", f"/api/programs/{bid}/messages?limit=10&before={ids[3]}")
        self.assertEqual(([m["id"] for m in page["messages"]], page["has_more"]), (ids[:3], False))
        await self.call("GET", f"/api/programs/{bid}/messages?limit=abc", expect=400)
        self.assertEqual((await self.call("GET", f"/api/programs/{bid}"))["last_message"], "msg 4")

        # screenshot attached to a tool message
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
        mid = self.h.ctx.db.x(
            "INSERT INTO messages(program_id, role, kind, content, tool, image, created_at) VALUES(?,?,?,?,?,?,?)",
            (bid, "tool", "tool_call", "", '{"call_id":"c","name":"desktop_screenshot","status":"ok"}', png, "t"))
        img = await self.c.get(f"/api/programs/{bid}/messages/{mid}/image")
        self.assertEqual((img.status, img.headers["Content-Type"], await img.read()), (200, "image/png", png))
        await self.call("GET", f"/api/programs/{bid}/messages/{ids[0]}/image", expect=404)
        other = await self.h.make_program("Other")
        await self.call("GET", f"/api/programs/{other['id']}/messages/{mid}/image", expect=404)   # not this program's message
        listed = (await self.call("GET", f"/api/programs/{bid}/messages"))["messages"][-1]
        self.assertIs(listed["tool"]["has_image"], True)
        self.assertNotIn("image", listed)

        # kill switch
        sub = self.h.ctx.events.subscribe()
        self.assertEqual(await self.call("POST", "/api/kill", {"on": True}), {"ok": True, "kill": True})
        self.assertTrue((await self.call("GET", "/api/state"))["kill"])
        out = await self.call("POST", f"/api/programs/{bid}/messages", {"text": "run"}, expect=409)
        self.assertIn("kill", out["error"].lower())
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        self.assertIn(b'event: grid.updated\ndata: {"kill":true}\n\n', frames)
        await self.call("POST", "/api/kill", {}, expect=400)
        await self.call("POST", "/api/kill", {"on": False})
        await self.call("POST", f"/api/programs/{bid}/messages", {"text": "run"})

    async def test_runtime_errors_become_api_errors(self):
        program = await self.h.make_program()
        self.h.runtime.kill = True                      # runtime refuses although the setting is off
        await self.call("POST", f"/api/programs/{program['id']}/messages", {"text": "x"}, expect=409)
        self.h.runtime.kill = False
        self.h.runtime.fail["stop"] = ValueError("bad state")
        self.assertEqual(await self.call("POST", f"/api/programs/{program['id']}/stop", expect=400), {"error": "bad state"})
        self.h.runtime.fail["stop"] = KeyError("no such run")
        await self.call("POST", f"/api/programs/{program['id']}/stop", expect=404)
        self.h.runtime.fail["stop"] = ZeroDivisionError("oops")
        out = await self.call("POST", f"/api/programs/{program['id']}/stop", expect=500)
        self.assertIn("error", out)

    async def test_approvals(self):
        program = await self.h.make_program()
        db = self.h.ctx.db
        aid = db.x("INSERT INTO approvals(program_id, message_id, tool, args, status, created_at) VALUES(?,?,?,?,?,?)",
                   (program["id"], 7, "shell_exec", '{"command":"rm -rf x"}', "pending", "t"))
        want = {"id": aid, "program_id": program["id"], "message_id": 7, "tool": "shell_exec", "args": {"command": "rm -rf x"},
                "status": "pending", "origin": None, "to": None, "gpu": None, "can_always": True, "created_at": "t"}
        self.assertEqual(await self.call("GET", "/api/approvals"), {"approvals": [want]})
        self.assertEqual((await self.call("GET", "/api/state"))["pending_approvals"], [want])
        await self.call("POST", f"/api/approvals/{aid}", {"decision": "maybe"}, expect=400)
        out = await self.call("POST", f"/api/approvals/{aid}", {"decision": "approve", "always": True})
        self.assertEqual(out["approval"]["status"], "approved")
        self.assertIn(("resolve_approval", aid, "approve", True), self.h.runtime.calls)
        await self.call("POST", f"/api/approvals/{aid}", {"decision": "deny"}, expect=409)
        await self.call("POST", "/api/approvals/999", {"decision": "deny"}, expect=404)
        self.assertEqual(await self.call("GET", "/api/approvals"), {"approvals": []})


class BrainApiTests(ApiCase):
    async def test_program_and_shared_files(self):
        program = await self.h.make_program()
        base = f"/api/programs/{program['id']}/brain"
        out = await self.call("PUT", f"{base}/Playbook.md", {"content": "# Playbook\nstep one\n"}, expect=201)
        self.assertEqual((out["name"], out["content"], out["mode"], out["enabled"], out["scope"]),
                         ("Playbook.md", "# Playbook\nstep one\n", "reference", True, "program"))
        out = await self.call("PUT", f"{base}/Playbook.md", {"mode": "always", "enabled": False})
        self.assertEqual((out["content"], out["mode"], out["enabled"]), ("# Playbook\nstep one\n", "always", False))
        await self.call("PUT", f"{base}/Playbook.md", {"enabled": True})
        await self.call("PUT", "/api/brain/shared/House%20Rules.md", {"content": "be kind", "mode": "always"}, expect=201)

        listing = await self.call("GET", base)
        self.assertEqual([(f["name"], f["scope"]) for f in listing["files"]],
                         [("IDENTITY.md", "program"), ("Playbook.md", "program"), ("MEMORY.md", "program"), ("House Rules.md", "shared")])
        ident = await self.call("GET", f"{base}/IDENTITY.md")
        self.assertEqual(listing["always_chars"], len(ident["content"]) + len("# Playbook\nstep one\n") + len("be kind"))
        self.assertEqual(listing["budget_chars"], 48000)
        shared = await self.call("GET", "/api/brain/shared")
        self.assertEqual([f["name"] for f in shared["files"]], ["House Rules.md"])
        self.assertEqual((await self.call("GET", "/api/brain/shared/House%20Rules.md"))["content"], "be kind")

        await self.call("GET", f"{base}/House%20Rules.md", expect=404)     # shared files live under /api/brain/shared
        await self.call("DELETE", f"{base}/Playbook.md")
        await self.call("DELETE", f"{base}/Playbook.md", expect=404)
        await self.call("GET", f"{base}/Playbook.md", expect=404)
        await self.call("DELETE", "/api/brain/shared/House%20Rules.md")
        await self.call("GET", "/api/programs/999/brain", expect=404)

    async def test_names_are_confined(self):
        import yarl
        program = await self.h.make_program()
        base = f"/api/programs/{program['id']}/brain"
        (self.h.data / "victim.md").write_text("secret", encoding="utf-8")
        for name in ("..%2F..%2Fvictim.md", "%2E%2E%2Fvictim.md", "..%5Cvictim.md", "x.txt", ".hidden.md", "a%00.md",
                     "%2Fetc%2Fpasswd.md", "x" * 90 + ".md"):
            for method in ("GET", "PUT", "DELETE"):
                kwargs = {"headers": H}
                if method == "PUT":
                    kwargs["json"] = {"content": "pwned"}
                resp = await self.c.request(method, yarl.URL(f"{base}/{name}", encoded=True), **kwargs)
                self.assertIn(resp.status, (400, 404), f"{method} {name}")
                self.assertNotIn("secret", await resp.text())
        self.assertEqual((self.h.data / "victim.md").read_text(encoding="utf-8"), "secret")
        await self.call("PUT", f"{base}/ok.md", {"content": 5}, expect=400)
        await self.call("PUT", f"{base}/ok.md", {"content": "x", "mode": "sometimes"}, expect=400)


class ResourceTests(ApiCase):
    async def test_resources_env_is_write_only_and_pushed_to_gridctl(self):
        program = await self.h.make_program()
        url = f"/api/programs/{program['id']}/resources"
        fake = self.h.ctx.gridctl.backend
        out = await self.call("PUT", url, {"resources": [
            {"name": "Build NAS", "kind": "smb", "location": "smb://nas/builds", "notes": "nightly builds",
             "env": {"NAS_USER": "bob", "NAS_PASS": "s3cret pass"}},
            {"name": "Wiki", "kind": "url", "location": "https://wiki.local"},
        ]})
        nas, wiki = out["resources"]
        self.assertEqual((nas["env"], nas["env_keys"]), ({"NAS_USER": "", "NAS_PASS": ""}, ["NAS_USER", "NAS_PASS"]))
        self.assertNotIn("s3cret", json.dumps(out))
        self.assertEqual(fake.programs["scout"]["env"], "NAS_USER=bob\nNAS_PASS=s3cret pass\n")
        self.assertNotIn("s3cret", json.dumps(await self.call("GET", url)))
        self.assertNotIn("s3cret", json.dumps(await self.call("GET", "/api/audit")))

        # "" keeps the stored value; a new value replaces; ids are stable; removed keys disappear
        out = await self.call("PUT", url, {"resources": [
            {"id": nas["id"], "name": "NAS renamed", "kind": "smb", "env": {"NAS_USER": "", "NAS_PASS": "new", "EMPTY": ""}},
            {"name": "DB", "kind": "database", "env": {"DB_URL": "postgres://x"}},
        ]})
        self.assertEqual([r["name"] for r in out["resources"]], ["NAS renamed", "DB"])
        self.assertEqual(out["resources"][0]["id"], nas["id"])
        self.assertEqual(fake.programs["scout"]["env"], "NAS_USER=bob\nNAS_PASS=new\nDB_URL=postgres://x\n")
        n = len([c for c in fake.calls if c[0] == "program-env"])
        await self.call("PUT", url, {"resources": [
            {"id": nas["id"], "name": "NAS again", "kind": "smb", "env": {"NAS_USER": "", "NAS_PASS": ""}},
            {"name": "DB", "kind": "database", "env": {"DB_URL": ""}}]})
        self.assertEqual(len([c for c in fake.calls if c[0] == "program-env"]), n)      # env unchanged -> no restart
        await self.call("PUT", url, {"resources": []})
        self.assertEqual(fake.programs["scout"]["env"], "")
        self.assertEqual((await self.call("GET", url))["resources"], [])

    async def test_resource_validation(self):
        program = await self.h.make_program()
        url = f"/api/programs/{program['id']}/resources"
        for res in ({"name": ""}, {"name": "x", "kind": "weird"}, {"name": "x", "env": {"lower": "v"}},
                    {"name": "x", "env": {"A": "line1\nINJECTED=1"}}, {"name": "x", "env": {"PATH": "/evil"}},
                    {"name": "x", "env": {"LD_PRELOAD": "/x.so"}}, {"name": "x", "env": {"CYBERTRON_X": "1"}},
                    {"name": "x", "env": {"1BAD": "v"}}, {"name": "x", "env": ["A=1"]}, "nope"):
            await self.call("PUT", url, {"resources": [res]}, expect=400)
        await self.call("PUT", url, {"resources": "nope"}, expect=400)
        self.assertEqual([c for c in self.h.ctx.gridctl.backend.calls if c[0] == "program-env"], [])
        self.h.ctx.gridctl.backend.fail["program-env"] = "disk full"
        await self.call("PUT", url, {"resources": [{"name": "x", "env": {"A": "1"}}]}, expect=502)
        self.assertEqual((await self.call("GET", url))["resources"], [])

    async def test_routines(self):
        program = await self.h.make_program()
        url = f"/api/programs/{program['id']}/routines"
        out = await self.call("POST", url, {"name": "Morning scan", "schedule": "0 9 * * 1-5", "prompt": "scan"}, expect=201)
        r = out["routine"]
        self.assertEqual((r["name"], r["schedule"], r["prompt"], r["enabled"], r["program_id"]),
                         ("Morning scan", "0 9 * * 1-5", "scan", True, program["id"]))
        self.assertEqual((r["last_run_at"], r["last_status"]), (None, None))
        r2 = (await self.call("POST", url, {"name": "Poll", "schedule": "every 30m", "prompt": "poll", "enabled": False},
                              expect=201))["routine"]
        self.assertIsNone(r2["next_run_at"])
        for bad in ({"name": "x", "schedule": "whenever", "prompt": "p"}, {"name": "x", "schedule": "* * *", "prompt": "p"},
                    {"name": "", "schedule": "every 5m", "prompt": "p"}, {"name": "x", "schedule": "every 5m", "prompt": ""}):
            await self.call("POST", url, bad, expect=400)
        self.assertEqual([x["id"] for x in (await self.call("GET", url))["routines"]], [r["id"], r2["id"]])
        out = await self.call("PUT", f"/api/routines/{r['id']}", {"schedule": "every 2h", "enabled": False})
        self.assertEqual((out["schedule"], out["enabled"], out["next_run_at"]), ("every 2h", False, None))
        await self.call("PUT", f"/api/routines/{r['id']}", {"schedule": "nonsense"}, expect=400)
        await self.call("POST", f"/api/routines/{r['id']}/run")
        self.assertIn(("run_routine", r["id"]), self.h.runtime.calls)
        await self.call("POST", "/api/kill", {"on": True})
        await self.call("POST", f"/api/routines/{r['id']}/run", expect=409)
        await self.call("DELETE", f"/api/routines/{r['id']}")
        await self.call("DELETE", f"/api/routines/{r['id']}", expect=404)
        await self.call("PUT", "/api/routines/999", {"name": "x"}, expect=404)


class FileTests(ApiCase):
    async def test_list_upload_download(self):
        program = await self.h.make_program()
        bid = program["id"]
        listing = await self.call("GET", f"/api/programs/{bid}/files")
        self.assertEqual(listing["path"], "/home/program-scout")
        self.assertIn("README.txt", [e["name"] for e in listing["entries"]])
        payload = os.urandom(200_000)
        resp = await self.c.put(f"/api/programs/{bid}/file", params={"path": "data set.bin"}, data=payload, headers=H)
        self.assertEqual(resp.status, 200, await resp.text())
        out = await resp.json()
        self.assertEqual((out["size"], out["path"]), (200_000, "/home/program-scout/.cybertron/inbox/data set.bin"))
        inbox = await self.call("GET", f"/api/programs/{bid}/files?path=/home/program-scout/.cybertron/inbox")
        self.assertEqual([(e["name"], e["size"]) for e in inbox["entries"]], [("data set.bin", 200_000)])
        dl = await self.c.get(f"/api/programs/{bid}/file", params={"path": out["path"]})
        self.assertEqual(dl.status, 200)
        self.assertEqual(await dl.read(), payload)
        self.assertEqual(dl.headers["Content-Type"], "application/octet-stream")     # never rendered in our origin
        self.assertTrue(dl.headers["Content-Disposition"].startswith('attachment; filename="data set.bin"'))
        self.assertEqual(dl.headers["Content-Length"], "200000")
        await self.call("GET", f"/api/programs/{bid}/file?path=/nope", expect=404)
        await self.call("GET", f"/api/programs/{bid}/file", expect=400)
        await self.call("GET", f"/api/programs/{bid}/files?path=/nope", expect=404)
        resp = await self.c.put(f"/api/programs/{bid}/file", data=b"x", headers=H)
        self.assertEqual(resp.status, 400)
        resp = await self.c.put(f"/api/programs/{bid}/file", params={"path": "x"}, data=b"x")
        self.assertEqual(resp.status, 403)                                            # CSRF header required

    async def test_upload_size_limit(self):
        from cybertron import api_programs
        program = await self.h.make_program()
        old = api_programs.MAX_UPLOAD
        api_programs.MAX_UPLOAD = 100_000
        try:
            resp = await self.c.put(f"/api/programs/{program['id']}/file", params={"path": "big"}, data=b"x" * 100_001, headers=H)
            self.assertEqual(resp.status, 413)

            async def gen():            # chunked upload without Content-Length
                for _ in range(30):
                    yield b"y" * 10_000
            resp = await self.c.put(f"/api/programs/{program['id']}/file", params={"path": "big2"}, data=gen(), headers=H)
            self.assertEqual(resp.status, 413)
        finally:
            api_programs.MAX_UPLOAD = old
        inbox = await self.call("GET", f"/api/programs/{program['id']}/files?path=.cybertron/inbox")
        self.assertEqual(inbox["entries"], [])

    async def _after_a_refused_upload(self, length: int, *parts: int):
        """Send parts of an upload of ``length`` bytes, which is then refused. Returns the headers of the reply
        and the connection."""
        h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(h.close)
        program = await h.make_program()
        arrived = asyncio.Event()

        async def refuse(slug, path, chunks):
            await arrived.wait()
            raise ProgramdError(507, "the disk of the program is full")

        h.ctx.programd.write_file = refuse
        reader, writer = await asyncio.open_connection("127.0.0.1", h.client.port)
        self.addCleanup(writer.close)
        writer.write(b"PUT /api/programs/%d/file?path=big HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Cybertron: 1\r\n"
                     b"Content-Length: %d\r\n\r\n" % (program["id"], length))
        feed, received = StreamReader.feed_data, []

        def count(stream, data, *more):
            received.append(len(data))
            return feed(stream, data, *more)

        with mock.patch.object(StreamReader, "feed_data", count):
            sent = 0
            for part in parts:
                writer.write(b"x" * part)
                sent += part
                async with asyncio.timeout(10):         # the server has it, however busy this machine is
                    while sum(received) < sent:
                        await asyncio.sleep(0.01)
        arrived.set()
        head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)).lower()
        self.assertIn(b" 502 ", head.split(b"\r\n")[0])
        self.assertIn(b"disk", await reader.readexactly(int(head.split(b"content-length: ")[1].split(b"\r\n")[0])))
        return head, reader, writer

    async def test_the_connection_is_usable_after_a_refused_upload(self):
        """All of it has arrived when the reply is made, and it is more than aiohttp reads ahead (128 KB): the
        next request on this connection used to wait for 75 seconds and then failed. The second part is small
        enough to arrive in one piece, so that aiohttp stops reading with nothing left to read."""
        head, reader, writer = await self._after_a_refused_upload(132_000, 120_000, 12_000)
        self.assertNotIn(b"connection: close", head)
        writer.write(b"GET /api/auth HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        self.assertIn(b" 200 ", await asyncio.wait_for(reader.readline(), 5))

    async def test_an_upload_that_is_refused_half_way_ends_the_connection(self):
        """The client is told not to use it again, and what it still sends is not taken for a request."""
        head, reader, writer = await self._after_a_refused_upload(400_000, 20_000)
        self.assertIn(b"connection: close", head)
        writer.write(b"x" * 380_000 + b"GET /api/auth HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        try:
            self.assertEqual(await asyncio.wait_for(reader.read(), 5), b"")
        except ConnectionResetError:
            pass                            # closed while the rest was still on its way


class EventStreamTests(ApiCase):
    async def test_sse_delivers_events_and_ends_on_shutdown(self):
        resp = await self.c.get("/api/events")
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.headers["Content-Type"].startswith("text/event-stream"))
        self.assertEqual(await resp.content.readuntil(b"\n\n"), b"retry: 2000\n: connected\n\n")
        program = await self.h.make_program()
        while True:                                         # brain.updated frames may come first
            frame = await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 5)
            if frame.startswith(b"event: program.updated\ndata: "):
                break
        data = json.loads(frame.split(b"data: ", 1)[1])
        self.assertEqual(data["program"]["id"], program["id"])
        self.h.ctx.events.publish("message.delta", {"program_id": 1, "message_id": 2, "field": "content", "text": "hé\nllo"})
        while True:
            frame = await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 5)
            if frame.startswith(b"event: message.delta"):
                break
        self.assertEqual(json.loads(frame.split(b"data: ", 1)[1])["text"], "hé\nllo")
        self.h.ctx.events.close()                           # what on_shutdown does
        rest = await asyncio.wait_for(resp.content.read(), 5)
        self.assertNotIn(b"event: message.delta", rest)
        self.assertEqual(self.h.ctx.events.subscriber_count, 0)

    async def test_sse_requires_auth(self):
        self.c.session.cookie_jar.clear()
        resp = await self.c.get("/api/events")
        self.assertEqual(resp.status, 401)


class StateTests(ApiCase):
    async def test_state_shape_and_audit(self):
        await self.h.make_provider()
        await self.h.make_program()
        state = await self.call("GET", "/api/state")
        self.assertEqual(set(state), {"version", "kill", "programs", "providers", "pending_approvals", "browser", "hostname",
                                      "auth", "bind", "allow_from", "speech", "teams", "gpu"})
        self.assertEqual(state["gpu"], {"available": True, "state": "unavailable"})
        self.assertEqual(state["teams"], {"enabled": False, "needs_you": 0})
        self.assertIn(state["browser"], ("chrome", "chromium"))
        self.assertEqual((state["kill"], len(state["programs"]), len(state["providers"])), (False, 1, 1))
        self.assertEqual(set(state["programs"][0]), {
            "id", "slug", "name", "role", "color", "provider_id", "model", "approval_mode", "allowed_tools",
            "allow_sudo", "allow_internet", "max_steps", "status", "status_detail", "desktop", "display", "control",
            "alerts", "paused", "last_message", "last_activity_at", "created_at", "position", "avatar_version",
            "local_network", "paused_by", "own_paused", "team_hold", "team_run", "host_gpu_tools", "template"})
        audit = await self.call("GET", "/api/audit?limit=3")
        self.assertEqual(len(audit["entries"]), 3)
        self.assertEqual(set(audit["entries"][0]), {"id", "at", "actor", "action", "detail"})
        self.assertGreater(audit["entries"][0]["id"], audit["entries"][1]["id"])
        self.assertTrue(self.h.runtime.started)

    async def test_lifecycle_closes_runtime(self):
        runtime = self.h.runtime
        await self.h.client.close()
        self.assertTrue(runtime.closed)


class VncTests(ApiCase):
    async def test_fake_mode_returns_503_and_auth_is_required(self):
        program = await self.h.make_program()
        origin = {"Origin": f"http://{self.c.host}:{self.c.port}"}
        out = await self.call("GET", f"/api/programs/{program['id']}/vnc", headers=origin, expect=503)
        self.assertIn("error", out)
        await self.call("GET", f"/api/programs/{program['id']}/vnc", headers={}, expect=403)     # browsers always send Origin
        await self.call("GET", "/api/programs/999/vnc", expect=404)
        self.c.session.cookie_jar.clear()
        await self.call("GET", f"/api/programs/{program['id']}/vnc", headers=origin, expect=401)

    async def test_proxy_relays_bytes_both_ways(self):
        program = await self.h.make_program()
        sock_dir = tempfile.mkdtemp(prefix="ctv-", dir="/tmp" if os.path.isdir("/tmp") else None)
        sock_path = os.path.join(sock_dir, "vnc.sock")
        server_saw_eof = asyncio.Event()
        FLIP = bytes(b ^ 0xFF for b in range(256))

        async def fake_xvnc(reader, writer):
            writer.write(b"RFB 003.008\n")
            await writer.drain()
            try:
                while True:
                    data = await reader.read(65536)
                    if not data:
                        break
                    writer.write(data.translate(FLIP))   # answer with every byte inverted
                    await writer.drain()
            finally:
                server_saw_eof.set()
                writer.close()

        server = await asyncio.start_unix_server(fake_xvnc, path=sock_path)
        hub: vnc.VncHub = self.h.ctx.vnc
        hub.fake = False
        hub.socket_path = lambda slug: sock_path if slug == "scout" else "/nonexistent/vnc.sock"
        try:
            url = f"/api/programs/{program['id']}/vnc"
            origin = {"Origin": f"http://{self.c.host}:{self.c.port}"}
            # plain GET without an upgrade is refused before touching the socket
            await self.call("GET", url, headers=origin, expect=400)
            with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
                await self.c.ws_connect(url)                      # no Origin: not a browser of ours
            self.assertEqual(cm.exception.status, 403)
            with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
                await self.c.ws_connect(url, headers={"Origin": "https://evil.example"})
            self.assertEqual(cm.exception.status, 403)

            ws = await self.c.ws_connect(url, protocols=("binary",), headers=origin)
            self.assertEqual(ws.protocol, "binary")
            msg = await ws.receive(timeout=5)
            self.assertEqual((msg.type, msg.data), (aiohttp.WSMsgType.BINARY, b"RFB 003.008\n"))
            await ws.send_bytes(b"\x01\x02\x03")
            self.assertEqual((await ws.receive(timeout=5)).data, b"\xfe\xfd\xfc")
            big = os.urandom(600_000)                # larger than one read chunk: order must be preserved
            await ws.send_bytes(big)
            got = b""
            while len(got) < len(big):
                got += (await ws.receive(timeout=5)).data
            self.assertEqual(got, big.translate(FLIP))
            self.assertEqual(hub.count(program["id"]), 1)
            await ws.close()
            await asyncio.wait_for(server_saw_eof.wait(), 5)      # closing the browser side closes the socket
            for _ in range(50):
                if hub.count(program["id"]) == 0:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(hub.count(program["id"]), 0)

            # the socket side closing ends the websocket
            server_saw_eof.clear()
            ws = await self.c.ws_connect(url, headers=origin)
            await ws.receive(timeout=5)
            await hub.close_program(program["id"])
            msg = await ws.receive(timeout=5)
            self.assertIn(msg.type, (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED))
            await ws.close()

            # desktop down -> clean 503 instead of an upgraded-then-dropped socket
            other = await self.h.make_program("Other")
            with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
                await self.c.ws_connect(f"/api/programs/{other['id']}/vnc", headers=origin)
            self.assertEqual(cm.exception.status, 503)
        finally:
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
