"""CYBERTRON_AUTH=none, the default: there is no login (SPEC 4.1).

What must work with no cookie, no key and nothing typed, and what must still be refused because
it is now the only thing between a web page in the admin's browser and the grid: the Host
allow-list, the Origin check (every /api request, the SSE stream, the VNC WebSocket) and the
X-Cybertron header on every mutating request. Also the network rule that replaces the password
inside the server (access.py), and that the password login is still there as an opt-in.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import unittest
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from test_foundation_support import H, PASSWORD, TOKEN, Harness

from cybertron import access, auth  # noqa: E402
from cybertron.app import create_app  # noqa: E402


class NoLoginCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode="none")
        self.c = self.h.client
        self.origin = f"http://{self.c.host}:{self.c.port}"

    async def asyncTearDown(self):
        await self.h.close()

    async def status(self, method, path, **kwargs):
        resp = await self.c.request(method, path, **kwargs)
        await resp.read()
        return resp.status


class OpensStraightIntoTheGridTests(NoLoginCase):
    async def test_default_mode_is_none(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(access.AUTH_ENV, None)
            tmp = tempfile.mkdtemp(prefix="ctn-")
            try:
                app = create_app(data_dir=os.path.join(tmp, "d"), web_dir=tmp, novnc_dir=tmp, fake=True,
                                 runtime_factory=lambda ctx: None)
                self.assertEqual(app["ctx"].auth.mode, "none")
                self.assertFalse(app["ctx"].auth.enabled)
                app["ctx"].db.close()
                os.environ[access.AUTH_ENV] = "password"
                app = create_app(data_dir=os.path.join(tmp, "d2"), web_dir=tmp, novnc_dir=tmp, fake=True,
                                 runtime_factory=lambda ctx: None)
                self.assertEqual(app["ctx"].auth.mode, "password")
                app["ctx"].db.close()
                # a typo must not silently mean "no login"
                os.environ[access.AUTH_ENV] = "pasword"
                with self.assertRaises(ValueError):
                    create_app(data_dir=os.path.join(tmp, "d3"), web_dir=tmp, novnc_dir=tmp, fake=True,
                               runtime_factory=lambda ctx: None)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    async def test_auth_endpoint_says_so(self):
        resp = await self.c.get("/api/auth")
        self.assertEqual(await resp.json(), {"setup_required": False, "authenticated": True, "auth": "none"})

    async def test_root_is_always_the_app_and_no_cookie_is_ever_set(self):
        for path in ("/", "/index.html"):
            resp = await self.c.get(path)
            self.assertEqual(resp.status, 200)
            self.assertIn("APP", await resp.text())
            self.assertNotIn("Set-Cookie", resp.headers)
        # a stale cookie from the password days changes nothing
        resp = await self.c.get("/", headers={"Cookie": "cybertron_session=stale"})
        self.assertIn("APP", await resp.text())
        for method, path, body in (("GET", "/api/auth", None), ("GET", "/api/state", None),
                                   ("POST", "/api/kill", {"on": False}), ("POST", "/api/ticket", {"path": "/api/state"})):
            resp = await self.c.request(method, path, json=body, headers=H)
            self.assertEqual(resp.status, 200, path)
            self.assertNotIn("Set-Cookie", resp.headers, path)
        self.assertEqual(len(self.c.session.cookie_jar), 0)
        self.assertEqual(self.h.ctx.db.q("SELECT * FROM sessions"), [])

    async def test_plain_same_origin_use_works_with_nothing_at_all(self):
        """The whole life of a program with no cookie, no session key and no ticket."""
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as bare:
            base = f"http://{self.c.host}:{self.c.port}"
            async with bare.get(base + "/api/state") as resp:
                self.assertEqual(resp.status, 200)
                state = await resp.json()
            self.assertEqual((state["auth"], state["bind"], state["allow_from"]), ("none", "127.0.0.1", []))
            browser = {**H, "Origin": base}                 # what the web UI sends
            async with bare.post(base + "/api/providers", headers=browser, json={
                    "name": "P", "base_url": "https://llm.example/v1", "model": "m", "api_key": "k"}) as resp:
                self.assertEqual(resp.status, 201)
            async with bare.post(base + "/api/programs", headers=browser, json={"name": "Scout", "role": "r"}) as resp:
                self.assertEqual(resp.status, 201)
                program = (await resp.json())["program"]
            async with bare.get(base + f"/api/programs/{program['id']}/messages") as resp:
                self.assertEqual(resp.status, 200)
            async with bare.get(base + f"/api/programs/{program['id']}/screenshot") as resp:     # an <img>-style GET
                self.assertEqual(resp.status, 200)
            async with bare.delete(base + f"/api/programs/{program['id']}", headers=browser) as resp:
                self.assertEqual(resp.status, 200)

    async def test_login_routes_are_disabled(self):
        for path, body in (("/api/login", {"password": PASSWORD}),
                           ("/api/setup", {"token": TOKEN, "password": PASSWORD}),
                           ("/api/password", {"current": PASSWORD, "password": "another password"}),
                           ("/api/logout", {})):
            out = await self.h.call("POST", path, body, expect=409)
            self.assertIn("Login is disabled", out["error"])
        self.assertIsNone(self.h.ctx.db.get_setting("admin_pw"))          # setup did not set a password
        self.assertEqual(len(self.c.session.cookie_jar), 0)

    async def test_no_setup_token_is_read_or_generated(self):
        self.assertIsNone(self.h.ctx.auth.setup_token_file)
        self.assertFalse((self.h.data / "setup-token").exists())
        with mock.patch.object(auth.Auth, "setup_token", side_effect=AssertionError("token touched")):
            h2 = await Harness.start(auth_mode="none")
            try:
                self.assertEqual((await h2.client.get("/api/auth")).status, 200)
            finally:
                await h2.close()

    async def test_tickets_are_harmless(self):
        out = await self.h.call("POST", "/api/ticket", {"path": "/api/state"})
        self.assertTrue(out["ticket"])
        self.assertEqual(await self.status("GET", "/api/state?ticket=" + out["ticket"]), 200)
        self.assertEqual(await self.status("GET", "/api/state?ticket=wrong"), 200)

    async def test_audit_actor_is_still_user(self):
        await self.h.call("POST", "/api/kill", {"on": True})
        entries = (await self.h.call("GET", "/api/audit"))["entries"]
        mine = [e for e in entries if e["action"] == "grid.kill_on"]
        self.assertEqual([e["actor"] for e in mine], ["user"])


class BrowserSideProtectionTests(NoLoginCase):
    """Nothing here needs a password to be refused."""

    async def test_cross_origin_post_is_refused(self):
        for origin in ("https://evil.example", "null", f"http://{self.c.host}:{self.c.port + 1}",
                       f"http://localhost:{self.c.port}"):         # another name for us is another origin
            self.assertEqual(await self.status("POST", "/api/kill", json={"on": True},
                                               headers={**H, "Origin": origin}), 403, origin)
        self.assertEqual((await self.h.call("GET", "/api/state"))["kill"], False)
        # ... and the same request from our own origin is fine
        self.assertEqual(await self.status("POST", "/api/kill", json={"on": False},
                                           headers={**H, "Origin": self.origin}), 200)

    async def raw(self, request: str) -> int:
        """Status of a request written byte for byte (what a client library would not send)."""
        reader, writer = await asyncio.open_connection(self.c.host, self.c.port)
        try:
            writer.write(request.encode("ascii"))
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), 5)
            return int(line.split()[1])
        finally:
            writer.close()

    def raw_post(self, path: str, *headers: str, host: str | None = None) -> str:
        body = '{"on":true}'
        lines = [f"POST {path} HTTP/1.1", f"Host: {host or f'{self.c.host}:{self.c.port}'}",
                 "Content-Type: application/json", f"Content-Length: {len(body)}", "Connection: close", *headers]
        return "\r\n".join(lines) + "\r\n\r\n" + body

    async def test_origin_and_host_parsing_has_no_side_doors(self):
        ours, port = self.origin, self.c.port
        csrf = "X-Cybertron: 1"
        refused = {
            "two Origin headers, ours first": self.raw_post("/api/kill", csrf, f"Origin: {ours}", "Origin: http://evil.example"),
            "two Origin headers, ours last": self.raw_post("/api/kill", csrf, "Origin: http://evil.example", f"Origin: {ours}"),
            "empty Origin": self.raw_post("/api/kill", csrf, "Origin: "),
            "userinfo in Origin": self.raw_post("/api/kill", csrf, f"Origin: http://evil.example@{self.c.host}:{port}"),
            "our address as a prefix": self.raw_post("/api/kill", csrf, f"Origin: {ours}.evil.example"),
            "Origin without scheme": self.raw_post("/api/kill", csrf, f"Origin: {self.c.host}:{port}"),
            "browser says same-site": self.raw_post("/api/kill", csrf, f"Origin: {ours}", "Sec-Fetch-Site: same-site"),
            "CSRF header with another value": self.raw_post("/api/kill", "X-Cybertron: true"),
            "CSRF header twice": self.raw_post("/api/kill", "X-Cybertron: 0", "X-Cybertron: 1"),
            # the path the middleware sees is the path the router sees
            "encoded path, no CSRF header": self.raw_post("/%61pi/kill"),
            "doubled slash, no CSRF header": self.raw_post("/api//kill"),
        }
        for name, request in refused.items():
            self.assertEqual(await self.raw(request), 403, name)
        misdirected = {
            "our IP as a sub-domain": f"{self.c.host}.evil.example:{port}",
            "decimal IP": f"2130706433:{port}",
            "userinfo in Host": f"evil.example@{self.c.host}:{port}",
            "name with our port": f"evil.example:{port}",
        }
        for name, host in misdirected.items():
            self.assertEqual(await self.raw(self.raw_post("/api/kill", csrf, host=host)), 421, name)
        # none of the above went through
        self.assertEqual((await self.h.call("GET", "/api/state"))["kill"], False)
        # paths that only look like the API never reach a handler that changes anything
        for path in ("//api/kill", "/API/kill", "/x/../api/kill", "/js/..%2fapi/kill"):
            self.assertIn(await self.raw(self.raw_post(path, csrf)), (404, 405), path)
        self.assertEqual((await self.h.call("GET", "/api/state"))["kill"], False)
        # documented decision: no Origin at all (curl, a script) is fine WITH the CSRF header ...
        self.assertEqual(await self.raw(self.raw_post("/api/kill", csrf)), 200)
        self.assertEqual((await self.h.call("GET", "/api/state"))["kill"], True)

    async def test_no_cors_headers_and_no_preflight(self):
        """A foreign page can only add X-Cybertron after a successful CORS preflight. There is none."""
        resp = await self.c.request("OPTIONS", "/api/kill", headers={
            "Origin": "https://evil.example", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-cybertron"})
        await resp.read()
        self.assertGreaterEqual(resp.status, 400)
        for r in (resp, await self.c.get("/api/state"), await self.c.get("/api/state", headers={"Origin": self.origin})):
            await r.read()
            self.assertFalse([k for k in r.headers if k.lower().startswith("access-control-")])
            self.assertEqual(r.headers.get("Cross-Origin-Resource-Policy"), "same-origin")
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")

    async def test_no_get_route_changes_anything(self):
        """GET is the one method a foreign page can send without Origin (an <img>, a link) to a
        plain-http address, where browsers send no Sec-Fetch-Site either. So every route that
        changes state must be POST/PUT/DELETE, and those all need the CSRF header."""
        from cybertron import auth as auth_mod
        handlers_by_method: dict = {}
        for route in self.h.app.router.routes():
            info = route.resource.get_info() if route.resource is not None else {}
            path = info.get("path") or info.get("formatter") or ""
            if path.startswith("/api/"):
                handlers_by_method.setdefault(route.method, set()).add(route.handler.__name__)
        self.assertEqual(set(handlers_by_method) - {"GET", "HEAD", "POST", "PUT", "DELETE"}, set())
        readers = handlers_by_method["GET"] | handlers_by_method.get("HEAD", set())
        for name in sorted(readers):
            self.assertRegex(name, r"^(get_|list_|provider_models$|vnc_handler$)", name)
        self.assertTrue(auth_mod.SAFE_METHODS <= {"GET", "HEAD", "OPTIONS"})

    async def test_missing_csrf_header_is_refused_on_every_mutating_route(self):
        program = await self.h.make_program()
        for method, path, body in (("POST", "/api/kill", {"on": True}),
                                   ("POST", "/api/programs", {"name": "X", "role": "r"}),
                                   ("PUT", f"/api/programs/{program['id']}", {"name": "Y"}),
                                   ("DELETE", f"/api/programs/{program['id']}", None),
                                   ("POST", f"/api/programs/{program['id']}/messages", {"text": "hi"}),
                                   ("POST", "/api/ticket", {"path": "/api/state"}),
                                   ("POST", "/api/update/web", {"on": True, "confirm": True}),
                                   ("POST", "/api/update/web", {"on": False}),
                                   ("POST", "/api/gpu/on", {"confirm": True, "offer_digest": ""}), ("POST", "/api/gpu/off", {}),
                                   ("POST", "/api/gpu/clear-halt", {"confirm": True}), ("POST", "/api/gpu/stop", {}),
                                   ("POST", "/api/logout", {}), ("POST", "/api/password", {})):
            for headers in ({}, {"X-Cybertron": "0"}, {"Origin": self.origin}):
                self.assertEqual(await self.status(method, path, json=body, headers=headers), 403, (method, path))
        # a form post (no custom header possible without CORS preflight) from the right origin: still no
        resp = await self.c.post("/api/kill", data={"on": "true"}, headers={"Origin": self.origin})
        self.assertEqual(resp.status, 403)
        self.assertEqual((await self.h.call("GET", "/api/state"))["kill"], False)
        self.assertEqual(len((await self.h.call("GET", "/api/programs"))["programs"]), 1)

    async def test_bad_host_is_refused_everywhere(self):
        evil = f"rebind.attacker.example:{self.c.port}"
        for path in ("/", "/index.html", "/js/app.js", "/api/auth", "/api/state", "/api/events", "/api/programs/1/vnc"):
            resp = await self.c.get(path, headers={"Host": evil})
            self.assertEqual(resp.status, 421, path)
        # a rebound page is "same-origin" with its own Host and can send the CSRF header
        resp = await self.c.post("/api/kill", json={"on": True},
                                 headers={**H, "Host": evil, "Origin": f"http://{evil}"})
        self.assertEqual(resp.status, 421)
        self.assertEqual((await self.h.call("GET", "/api/state"))["kill"], False)

    async def test_cross_origin_reads_are_refused_too(self):
        for path in ("/api/state", "/api/auth", "/api/programs", "/api/audit"):
            self.assertEqual(await self.status("GET", path, headers={"Origin": "https://evil.example"}), 403, path)
            self.assertEqual(await self.status("GET", path, headers={"Origin": self.origin}), 200, path)
        # what the browser itself reports about the requesting page (cannot be forged by script)
        for site, want in (("cross-site", 403), ("same-site", 403), ("same-origin", 200), ("none", 200)):
            self.assertEqual(await self.status("GET", "/api/state", headers={"Sec-Fetch-Site": site}), want, site)
        self.assertEqual(await self.status("POST", "/api/kill", json={"on": False},
                                           headers={**H, "Sec-Fetch-Site": "same-site"}), 403)
        # the app shell and static files are public pages: they hold no data
        self.assertEqual(await self.status("GET", "/", headers={"Sec-Fetch-Site": "cross-site"}), 200)

    async def test_event_stream_checks_origin(self):
        self.assertEqual(await self.status("GET", "/api/events", headers={"Origin": "https://evil.example"}), 403)
        self.assertEqual(await self.status("GET", "/api/events", headers={"Sec-Fetch-Site": "cross-site"}), 403)
        resp = await self.c.get("/api/events", headers={"Origin": self.origin})
        try:
            self.assertEqual(resp.status, 200)
            self.assertTrue(resp.headers["Content-Type"].startswith("text/event-stream"))
            first = await asyncio.wait_for(resp.content.readline(), 5)
            self.assertEqual(first, b"retry: 2000\n")
            self.assertNotIn("Access-Control-Allow-Origin", resp.headers)
        finally:
            resp.close()

    async def test_vnc_websocket_needs_our_own_origin(self):
        program = await self.h.make_program()
        url = f"/api/programs/{program['id']}/vnc"
        upgrade = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
                   "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Protocol": "binary"}
        for label, headers in (("missing", {}), ("foreign", {"Origin": "https://evil.example"}),
                               ("null", {"Origin": "null"}),
                               ("other port", {"Origin": f"http://{self.c.host}:{self.c.port + 1}"})):
            self.assertEqual(await self.status("GET", url, headers={**upgrade, **headers}), 403, label)
            with self.assertRaises(aiohttp.WSServerHandshakeError) as caught:
                await self.c.ws_connect(url, headers=headers or None, origin=headers.get("Origin"))
            self.assertEqual(caught.exception.status, 403, label)
        # our own origin gets past every check (503: the fake grid has no desktops to show)
        out = await self.h.call("GET", url, headers={**upgrade, "Origin": self.origin}, expect=503)
        self.assertIn("simulation", out["error"])

    async def test_live_vnc_proxy_works_without_any_credential(self):
        program = await self.h.make_program()
        sock_dir = tempfile.mkdtemp(prefix="ctv-", dir="/tmp" if os.path.isdir("/tmp") else None)
        sock_path = os.path.join(sock_dir, "vnc.sock")

        async def fake_xvnc(reader, writer):
            writer.write(b"RFB 003.008\n")
            await writer.drain()
            data = await reader.read(100)
            writer.write(b"echo:" + data)
            await writer.drain()
            writer.close()

        server = await asyncio.start_unix_server(fake_xvnc, path=sock_path)
        hub = self.h.ctx.vnc
        hub.fake = False
        hub.socket_path = lambda slug: sock_path
        try:
            url = f"/api/programs/{program['id']}/vnc"
            for origin in (None, "https://evil.example"):
                with self.assertRaises(aiohttp.WSServerHandshakeError) as caught:
                    await self.c.ws_connect(url, origin=origin)
                self.assertEqual(caught.exception.status, 403)
            ws = await self.c.ws_connect(url, origin=self.origin, protocols=("binary",))    # no cookie, no ticket
            self.assertEqual(await ws.receive_bytes(timeout=5), b"RFB 003.008\n")
            await ws.send_bytes(b"hello")
            self.assertEqual(await ws.receive_bytes(timeout=5), b"echo:hello")
            await ws.close()
            self.assertEqual(len(self.c.session.cookie_jar), 0)
        finally:
            server.close()
            await server.wait_closed()
            shutil.rmtree(sock_dir, ignore_errors=True)


class PasswordModeIsStillThereTests(unittest.IsolatedAsyncioTestCase):
    """The opt-in for people who open the UI to a LAN. (The rest of the suite runs in it.)"""

    async def test_password_mode_needs_the_login(self):
        h = await Harness.start(auth_mode="password", login=False)
        try:
            c = h.client
            self.assertEqual(await (await c.get("/api/auth")).json(),
                             {"setup_required": True, "authenticated": False, "auth": "password"})
            self.assertEqual((await c.get("/api/state")).status, 401)
            self.assertIn("LOGIN", await (await c.get("/")).text())
            await h.call("POST", "/api/setup", {"token": TOKEN, "password": PASSWORD})
            state = await h.call("GET", "/api/state")
            self.assertEqual(state["auth"], "password")
            self.assertIn("APP", await (await c.get("/")).text())
            await h.call("POST", "/api/logout")
            self.assertEqual((await c.get("/api/state")).status, 401)
            await h.call("POST", "/api/login", {"password": PASSWORD})
            # the checks that carry "none" mode apply here as well
            self.assertEqual((await c.get("/api/state", headers={"Origin": "https://evil.example"})).status, 403)
            self.assertEqual((await c.get("/api/state", headers={"Sec-Fetch-Site": "cross-site"})).status, 403)
        finally:
            await h.close()


class AccessPolicyTests(unittest.IsolatedAsyncioTestCase):
    """access.py: the network rule the server applies itself (gridctl loads the same into nft)."""

    def test_parse_mode(self):
        for value in (None, "", "  ", "none", "NONE", '"none"'):
            self.assertEqual(access.parse_mode(value), "none", value)
        self.assertEqual(access.parse_mode("password"), "password")
        self.assertEqual(access.parse_mode(" Password "), "password")
        for value in ("off", "pasword", "0", "true", "none,password"):
            with self.assertRaises(ValueError):
                access.parse_mode(value)

    def test_allow_list_is_strict(self):
        nets, bad = access.parse_allow_from("192.168.64.1, 10.0.0.0/8,10.1.2.3 ;fe80::1,2001:db8::/32")
        self.assertEqual([str(n) for n in nets], ["10.0.0.0/8", "192.168.64.1/32", "2001:db8::/32", "fe80::1/128"])
        self.assertEqual(bad, [])
        for entry in ("192.168.1.5/24", "my-pc", "my-pc.local", "10.0.0.1-10.0.0.9", "fe80::1%eth0", "1.2.3",
                      "2130706433", "0x7f.1", "10.0.0.0/33", "*", "any", "10.0.0.1/", "10.0.0.1 10.0.0.2"):
            nets, bad = access.parse_allow_from(entry)
            self.assertEqual((nets, bad), ([], [entry]), entry)
        self.assertEqual(access.parse_allow_from(""), ([], []))
        self.assertEqual(access.parse_allow_from(None), ([], []))

    def test_loopback_bind_needs_no_list(self):
        for bind in ("127.0.0.1", "127.0.0.2", "::1", "[::1]", "localhost"):
            policy = access.AccessPolicy("none", bind, "")
            self.assertTrue(policy.loopback_only and not policy.restricted, bind)
            self.assertTrue(policy.allows("127.0.0.1"))
        self.assertEqual(access.AccessPolicy("none", None, None).bind, "127.0.0.1")

    def test_no_login_on_a_network_address_is_closed_by_default(self):
        policy = access.AccessPolicy("none", "0.0.0.0", "")
        self.assertTrue(policy.restricted)
        for remote in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(policy.allows(remote), remote)
        for remote in ("192.168.64.1", "10.0.0.1", "fe80::1", "8.8.8.8", None, "", "unknown", "::ffff:10.0.0.1"):
            self.assertFalse(policy.allows(remote), remote)

    def test_listed_sources_are_let_in(self):
        policy = access.AccessPolicy("none", "0.0.0.0", "192.168.64.1,10.20.0.0/16,fd00::/8,bogus")
        self.assertEqual(policy.invalid, ["bogus"])
        self.assertEqual(policy.allow_from, ["10.20.0.0/16", "192.168.64.1", "fd00::/8"])
        for remote in ("192.168.64.1", "10.20.3.4", "::ffff:192.168.64.1", "fd12::5", "fd12::5%eth0", "127.0.0.1"):
            self.assertTrue(policy.allows(remote), remote)
        for remote in ("192.168.64.2", "10.21.0.1", "fe80::1", "2001:db8::1"):
            self.assertFalse(policy.allows(remote), remote)
        self.assertEqual(policy.public(), {"auth": "none", "bind": "0.0.0.0",
                                           "allow_from": ["10.20.0.0/16", "192.168.64.1", "fd00::/8"]})

    def test_an_invalid_list_never_opens_the_door(self):
        policy = access.AccessPolicy("none", "0.0.0.0", "192.168.1.5/24")
        self.assertTrue(policy.restricted)
        self.assertFalse(policy.allows("192.168.1.5"))
        # password mode: a list that is only typos is still a list (closed), not "no list" (open)
        policy = access.AccessPolicy("password", "0.0.0.0", "nonsense")
        self.assertTrue(policy.restricted)
        self.assertFalse(policy.allows("192.168.1.5"))

    def test_password_mode_is_only_restricted_on_request(self):
        self.assertTrue(access.AccessPolicy("password", "0.0.0.0", "").allows("203.0.113.9"))
        policy = access.AccessPolicy("password", "0.0.0.0", "192.168.1.0/24")
        self.assertTrue(policy.allows("192.168.1.77"))
        self.assertFalse(policy.allows("203.0.113.9"))

    async def test_middleware_refuses_before_anything_else_runs(self):
        policy = access.AccessPolicy("none", "0.0.0.0", "192.168.64.1")
        middleware = access.make_middleware(policy)
        reached = []

        async def handler(request):
            reached.append(request.remote)
            return web.Response(text="ok")

        def request_from(ip):
            transport = mock.Mock()
            transport.get_extra_info = lambda name, default=None: (ip, 50000) if name == "peername" else default
            return make_mocked_request("GET", "/api/state", transport=transport)

        self.assertEqual((await middleware(request_from("192.168.64.1"), handler)).status, 200)
        self.assertEqual((await middleware(request_from("127.0.0.1"), handler)).status, 200)
        resp = await middleware(request_from("192.168.64.2"), handler)
        self.assertEqual(resp.status, 403)
        self.assertIn("CYBERTRON_ALLOW_FROM", resp.text)
        self.assertEqual(reached, ["192.168.64.1", "127.0.0.1"])

    async def test_policy_is_wired_into_the_app_and_reported(self):
        h = await Harness.start(auth_mode="none", bind="0.0.0.0", allow_from="192.168.64.1, 10.0.0.0/24")
        try:
            self.assertTrue(h.ctx.access.restricted)
            state = await h.call("GET", "/api/state")         # the test client is loopback
            self.assertEqual((state["auth"], state["bind"], state["allow_from"]),
                             ("none", "0.0.0.0", ["10.0.0.0/24", "192.168.64.1"]))
            # first middleware of the app: before the Host check, static files included
            self.assertEqual(h.app.middlewares[0].__name__, "access_middleware")
            h.ctx.access.networks = []
            with mock.patch.object(access.AccessPolicy, "allows", lambda self, remote: False):
                for path in ("/", "/js/app.js", "/api/auth", "/api/state"):
                    resp = await h.client.get(path)
                    self.assertEqual(resp.status, 403, path)
        finally:
            await h.close()

    async def test_env_feeds_the_policy(self):
        tmp = tempfile.mkdtemp(prefix="ctn-")
        try:
            with mock.patch.dict(os.environ, {access.ALLOW_ENV: "192.168.7.7", access.BIND_ENV: "0.0.0.0"}):
                os.environ.pop(access.AUTH_ENV, None)
                app = create_app(data_dir=os.path.join(tmp, "d"), web_dir=tmp, novnc_dir=tmp, fake=True,
                                 runtime_factory=lambda ctx: None)
                policy = app["ctx"].access
                self.assertEqual((policy.mode, policy.bind, policy.allow_from), ("none", "0.0.0.0", ["192.168.7.7"]))
                app["ctx"].db.close()
                # the address actually listened on (python -m cybertron --bind) wins over the env
                app = create_app(data_dir=os.path.join(tmp, "d2"), web_dir=tmp, novnc_dir=tmp, fake=True,
                                 runtime_factory=lambda ctx: None, bind="127.0.0.1")
                self.assertTrue(app["ctx"].access.loopback_only)
                app["ctx"].db.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


class ListenAddressTests(unittest.TestCase):
    """`python3 -m cybertron` on 127.0.0.1 also holds [::1]: otherwise any local user (a program) could
    listen there and BE http://localhost:<port> for a browser that tries IPv6 first."""

    def setUp(self):
        import socket
        from cybertron import __main__ as entry
        self.socket, self.entry = socket, entry
        try:
            probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            probe.bind(("::1", 0))
        except OSError:
            self.skipTest("no IPv6 loopback here")
        self.port = probe.getsockname()[1]
        probe.close()

    def test_loopback_bind_takes_both_loopback_addresses(self):
        self.assertEqual(self.entry.listen_hosts("127.0.0.1", self.port), ["127.0.0.1", "::1"])

    def test_other_bind_addresses_are_used_as_given(self):
        for bind in ("0.0.0.0", "192.168.64.5", "::1", "::"):
            self.assertEqual(self.entry.listen_hosts(bind, self.port), [bind])

    def test_a_squatter_on_ipv6_loopback_is_reported_not_fatal(self):
        squatter = self.socket.socket(self.socket.AF_INET6, self.socket.SOCK_STREAM)
        self.addCleanup(squatter.close)
        squatter.bind(("::1", self.port))
        squatter.listen(1)
        with self.assertLogs("cybertron", level="ERROR") as logs:
            self.assertEqual(self.entry.listen_hosts("127.0.0.1", self.port), ["127.0.0.1"])
        self.assertIn("[::1]:%d" % self.port, logs.output[0])
        self.assertIn("http://127.0.0.1:%d/" % self.port, logs.output[0])
