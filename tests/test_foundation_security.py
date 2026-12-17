"""Foundation security tests: socket peer authentication, bounded reads from programd, login rate
limiting under concurrency, Host allow-list, session keys and tickets, write-only provider
headers."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import shutil
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import H, PASSWORD, TOKEN, Harness  # noqa: E402

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from cybertron import auth, programd_client, hostcheck, peercred  # noqa: E402
from cybertron.programd_client import ProgramdClient, ProgramdError, FileStream, make_png  # noqa: E402
from cybertron.db import Database  # noqa: E402

HAVE_PEERCRED = peercred.supported() and hasattr(socket, "AF_UNIX")


def _sock_dir() -> str:
    # unix socket paths are short (104-108 bytes); stay out of deep temp dirs
    return tempfile.mkdtemp(prefix="cts-", dir="/tmp" if os.path.isdir("/tmp") else None)


class FakeProgramd:
    """A scriptable stand-in for programd on a real unix socket (what a hostile program could run)."""

    def __init__(self, slug: str = "scout"):
        self.slug = slug
        self.dir = _sock_dir()
        self.path = os.path.join(self.dir, "programd.sock")
        self.handlers: dict[str, object] = {}
        self.seen: list[web.Request] = []
        self.runner: web.AppRunner | None = None

    async def start(self) -> "FakeProgramd":
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._dispatch)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.UnixSite(self.runner, self.path).start()
        return self

    async def _dispatch(self, request: web.Request) -> web.StreamResponse:
        self.seen.append(request)
        handler = self.handlers.get(request.path)
        if handler is None:
            if request.path == "/v1/health":
                return web.json_response({"ok": True, "slug": self.slug, "display": ":10", "browser": "down"})
            return web.json_response({"error": "nope"}, status=404)
        return await handler(request)

    async def close(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
        shutil.rmtree(self.dir, ignore_errors=True)


async def _endless(request: web.Request) -> web.StreamResponse:
    """200 OK with a chunked body that never ends (64 KiB at a time)."""
    resp = web.StreamResponse(headers={"Content-Type": "application/json"})
    await resp.prepare(request)
    block = b" " * 65536
    with contextlib.suppress(ConnectionError, asyncio.CancelledError):
        while True:
            await resp.write(block)
    return resp


class PeerVerifierTests(unittest.TestCase):
    def test_exact_uid_is_required(self):
        events = []
        now = [0.0]
        v = peercred.PeerVerifier(lambda slug: {"a": 1001, "b": 1002}[slug], read_uid=lambda sock: 1001,
                                  on_mismatch=events.append, clock=lambda: now[0])
        v.check(object(), "a", "programd")                                   # the program's own daemon
        with self.assertRaises(peercred.PeerCredError) as cm:
            v.check(object(), "b", "programd")                               # a's daemon behind b's path
        self.assertIsInstance(cm.exception, PermissionError)
        self.assertEqual((cm.exception.expected, cm.exception.actual), (1002, 1001))
        self.assertEqual(events, [{"slug": "b", "socket": "programd", "expected_uid": 1002, "peer_uid": 1001}])
        with self.assertRaises(peercred.PeerCredError):
            v.check(object(), "b", "programd")
        self.assertEqual(len(events), 1)                                 # reports are rate limited ...
        with self.assertRaises(peercred.PeerCredError):
            v.check(object(), "b", "vnc")
        self.assertEqual(len(events), 2)                                 # ... per socket kind
        now[0] += 301
        with self.assertRaises(peercred.PeerCredError):
            v.check(object(), "b", "programd")
        self.assertEqual(len(events), 3)

    def test_fails_closed(self):
        v = peercred.PeerVerifier(lambda slug: {}[slug], read_uid=lambda sock: 0)
        with self.assertRaises(peercred.PeerCredError):                  # no such user -> refuse
            v.check(object(), "ghost", "programd")
        with self.assertRaises(peercred.PeerCredError):                  # nothing to verify -> refuse
            peercred.PeerVerifier(lambda s: 0, read_uid=lambda sock: 0).check(None, "a", "programd")

        def broken(sock):
            raise OSError("getsockopt failed")
        with self.assertRaises(peercred.PeerCredError):
            peercred.PeerVerifier(lambda s: 0, read_uid=broken).check(object(), "a", "programd")
        # disabled (simulation mode) and platforms without peer credentials do not check
        peercred.PeerVerifier(lambda s: 1, enabled=False, read_uid=lambda sock: 2).check(object(), "a", "programd")
        peercred.PeerVerifier(lambda s: 1, read_uid=lambda sock: None).check(object(), "a", "programd")

    def test_default_resolver_uses_the_program_user(self):
        with self.assertRaises(KeyError):
            peercred.program_uid("no-such-program-xyz")
        self.assertFalse(ProgramdClient(fake=True).verifier.enabled)
        self.assertTrue(ProgramdClient(fake=False).verifier.enabled)

    @unittest.skipUnless(HAVE_PEERCRED, "no peer credentials on this platform")
    def test_reads_the_listener_uid_from_a_real_socket(self):
        d = _sock_dir()
        try:
            server = socket.socket(socket.AF_UNIX)
            server.bind(os.path.join(d, "s"))
            server.listen(1)
            client = socket.socket(socket.AF_UNIX)
            client.connect(os.path.join(d, "s"))
            self.assertEqual(peercred.peer_uid(client), os.getuid())
            client.close()
            server.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipUnless(HAVE_PEERCRED, "no peer credentials on this platform")
class ProgramdPeerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.a = await FakeProgramd("alpha").start()
        self.b = await FakeProgramd("beta").start()
        self.paths = {"alpha": self.a.path, "beta": self.b.path}
        self.uids = {"alpha": os.getuid(), "beta": os.getuid()}
        self.events: list[dict] = []
        self.programd = ProgramdClient(fake=False, peer_uid=lambda slug: self.uids[slug],
                               socket_path=lambda slug: self.paths.get(slug, "/nonexistent/programd.sock"))
        self.programd.verifier.on_mismatch = self.events.append

    async def asyncTearDown(self):
        await self.programd.close()
        await self.a.close()
        await self.b.close()

    async def test_own_daemon_is_accepted_and_slug_header_is_sent(self):
        self.assertEqual(await self.programd.health("alpha"),
                         {"ok": True, "slug": "alpha", "display": ":10", "browser": "down"})
        self.assertEqual(self.a.seen[-1].headers["X-Cybertron-Slug"], "alpha")
        self.assertEqual(self.events, [])

    async def test_socket_served_by_another_uid_is_refused_everywhere(self):
        # What the server sees when program beta's socket path leads to a daemon run by somebody else
        # (e.g. a symlink to alpha's socket): the listener's uid is not beta's.
        self.uids["beta"] = os.getuid() + 1
        self.assertFalse((await self.programd.health("beta"))["ok"])
        out = await self.programd.call_tool("beta", "c1", "shell_exec", {"command": "id"}, 5)
        self.assertEqual((out["ok"], out["meta"]["error"]), (False, "unreachable"))
        for coro in (self.programd.screenshot("beta"), self.programd.list_files("beta", ""),
                     self.programd.write_file("beta", "x", b"data")):
            with self.assertRaises(ProgramdError) as cm:
                await coro
            self.assertEqual(cm.exception.status, 503)
        with self.assertRaises(ProgramdError) as cm:
            async with self.programd.open_file("beta", "x"):
                pass
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(self.b.seen, [])                 # not one request reached the daemon
        self.assertEqual(self.events, [{"slug": "beta", "socket": "programd", "expected_uid": os.getuid() + 1,
                                        "peer_uid": os.getuid()}])
        # the uid is resolved per connection: once the right user serves the socket it works again
        self.uids["beta"] = os.getuid()
        self.assertTrue((await self.programd.health("beta"))["ok"])

    async def test_symlink_to_another_programs_socket_is_caught_by_the_slug_check(self):
        # Same uid here (tests have only one), so this exercises the second line of defence.
        link = os.path.join(self.b.dir, "link.sock")
        os.symlink(self.a.path, link)
        self.paths["beta"] = link
        health = await self.programd.health("beta")
        self.assertFalse(health["ok"])
        self.assertIn("another program", health["error"])

    async def test_unknown_program_user_is_refused(self):
        self.programd.verifier.expected_uid = peercred.program_uid        # real resolver: no user program-alpha here
        self.assertFalse((await self.programd.health("alpha"))["ok"])
        self.assertEqual(self.a.seen, [])


class ProgramdLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.srv = await FakeProgramd("scout").start()
        self.programd = ProgramdClient(fake=False, peer_uid=lambda slug: os.getuid(), socket_path=lambda slug: self.srv.path)

    async def asyncTearDown(self):
        await self.programd.close()
        await self.srv.close()

    async def _timed(self, coro, limit=10.0):
        return await asyncio.wait_for(coro, limit)

    async def test_endless_bodies_fail_fast(self):
        for path in ("/v1/health", "/v1/screenshot", "/v1/files", "/v1/tool", "/v1/cancel", "/v1/file"):
            self.srv.handlers[path] = _endless
        self.assertFalse((await self._timed(self.programd.health("scout")))["ok"])
        out = await self._timed(self.programd.call_tool("scout", "c1", "shell_exec", {"command": "x"}, 30))
        self.assertEqual((out["ok"], out["meta"].get("status")), (False, 502))
        self.assertIn("too large", out["text"])
        for coro in (self.programd.screenshot("scout"), self.programd.list_files("scout", "")):
            with self.assertRaises(ProgramdError) as cm:
                await self._timed(coro)
            self.assertEqual(cm.exception.status, 502)
        self.assertFalse(await self._timed(self.programd.cancel("scout", "c1")))
        with self.assertRaises(ProgramdError) as cm:                         # upload reply
            await self._timed(self.programd.write_file("scout", "x", b"abc"))
        self.assertEqual(cm.exception.status, 502)

    async def test_declared_oversize_and_error_bodies(self):
        async def huge_length(request):
            resp = web.StreamResponse(headers={"Content-Length": str(10 * 1024 ** 3)})
            await resp.prepare(request)
            return resp

        async def endless_error(request):
            resp = web.StreamResponse(status=500)
            await resp.prepare(request)
            with contextlib.suppress(ConnectionError, asyncio.CancelledError):
                while True:
                    await resp.write(b"E" * 65536)
            return resp

        self.srv.handlers["/v1/screenshot"] = huge_length
        with self.assertRaises(ProgramdError) as cm:
            await self._timed(self.programd.screenshot("scout"))
        self.assertEqual(cm.exception.status, 502)
        self.srv.handlers["/v1/files"] = endless_error
        with self.assertRaises(ProgramdError) as cm:
            await self._timed(self.programd.list_files("scout", ""))
        self.assertEqual(cm.exception.status, 500)
        self.assertLessEqual(len(cm.exception.message), 300)

        async def gzip_claim(request):                                   # never decompressed for the program
            return web.Response(body=b"\x1f\x8b" + b"\x00" * 64, headers={"Content-Encoding": "gzip"},
                                content_type="application/json")
        self.srv.handlers["/v1/health"] = gzip_claim
        self.assertFalse((await self._timed(self.programd.health("scout")))["ok"])
        self.assertEqual(self.srv.seen[-1].headers.get("Accept-Encoding"), "identity")

    async def test_tool_result_is_bounded_and_images_are_validated(self):
        png = base64.b64encode(make_png(32, 20)).decode("ascii")
        reply = {}

        async def tool(request):
            return web.json_response(reply)
        self.srv.handlers["/v1/tool"] = tool

        reply.update(ok=True, text="A" * 30_000 + "MIDDLE" + "Z" * 2_000_000, meta={"k": "v"}, images=[
            {"mime": "text/html", "b64": png},                           # mime is taken from the bytes
            {"mime": "image/png", "b64": base64.b64encode(b"<script>alert(1)</script>" * 4).decode()},
            {"mime": "image/png", "b64": "A" * (programd_client.MAX_IMAGE_B64 + 4)},
            "junk", {"mime": "image/png"}, {"mime": "image/png", "b64": png}, {"mime": "image/png", "b64": png},
        ])
        out = await self.programd.call_tool("scout", "c1", "desktop_screenshot", {}, 30)
        self.assertTrue(out["ok"])
        self.assertLessEqual(len(out["text"]), programd_client.TEXT_CAP + 100)
        self.assertTrue(out["text"].startswith("AAAA") and out["text"].endswith("ZZZZ"))
        self.assertIn("cut by the control server", out["text"])
        self.assertEqual(out["images"], [{"mime": "image/png", "b64": png}, {"mime": "image/png", "b64": png}])
        self.assertEqual(out["meta"], {"k": "v"})

        reply.clear()
        reply.update(ok="yes", text=["not", "a", "string"], images={"b64": png}, meta={"big": "x" * 100_000})
        out = await self.programd.call_tool("scout", "c2", "shell_exec", {}, 30)
        self.assertEqual((out["ok"], out["images"], out["meta"]), (False, [], {}))
        self.assertIsInstance(out["text"], str)

        async def not_json(request):
            return web.Response(body=b"\xff\xfe{", content_type="application/json")
        self.srv.handlers["/v1/tool"] = not_json
        out = await self.programd.call_tool("scout", "c3", "shell_exec", {}, 30)
        self.assertEqual((out["ok"], out["meta"]["status"]), (False, 502))

        async def deep(request):
            return web.Response(body=b"[" * 200_000, content_type="application/json")
        self.srv.handlers["/v1/tool"] = deep
        out = await self.programd.call_tool("scout", "c4", "shell_exec", {}, 30)
        self.assertFalse(out["ok"])

    async def test_listing_and_health_are_rebuilt_field_by_field(self):
        async def files(request):
            return web.json_response({
                "path": "/home/program-scout", "home": "/home/program-scout", "evil": {"x": 1}, "entries": [
                    {"name": "a.txt", "type": "file", "size": 12, "mtime": 1700000000, "extra": "<b>"},
                    {"name": "dir", "type": "dir", "size": 999, "mtime": "soon"},
                    {"name": "weird", "type": {"$": 1}, "size": "big", "mtime": None},
                    {"name": "../../etc/passwd", "type": "file"}, {"name": 7}, "junk", {"name": ""},
                ]})
        self.srv.handlers["/v1/files"] = files
        self.assertEqual(await self.programd.list_files("scout", ""), {
            "path": "/home/program-scout", "home": "/home/program-scout", "entries": [
                {"name": "a.txt", "type": "file", "size": 12, "mtime": 1700000000},
                {"name": "dir", "type": "dir", "size": 0, "mtime": 0},
                {"name": "weird", "type": "file", "size": 0, "mtime": 0},
            ]})

        async def many(request):
            return web.json_response({"path": "/", "entries": [
                {"name": f"f{i}", "type": "file", "size": 1, "mtime": 1} for i in range(programd_client.MAX_LIST_ENTRIES + 50)]})
        self.srv.handlers["/v1/files"] = many
        out = await self.programd.list_files("scout", "")
        self.assertEqual((len(out["entries"]), out["truncated"]), (programd_client.MAX_LIST_ENTRIES, True))

        for bad in ([1, 2], {"path": "/", "entries": "nope"}):
            async def malformed(request, bad=bad):
                return web.json_response(bad)
            self.srv.handlers["/v1/files"] = malformed
            with self.assertRaises(ProgramdError) as cm:
                await self.programd.list_files("scout", "")
            self.assertEqual(cm.exception.status, 502)

        async def health(request):
            return web.json_response({"ok": True, "slug": "scout", "display": ":10", "browser": {"deep": [1] * 50},
                                      "junk": "x" * 5000})
        self.srv.handlers["/v1/health"] = health
        self.assertEqual(await self.programd.health("scout"), {"ok": True, "slug": "scout", "display": ":10", "browser": ""})

    async def test_file_stream_claims_are_not_passed_on(self):
        async def file(request):
            return web.Response(body=b"hello", content_type="text/html")
        self.srv.handlers["/v1/file"] = file
        async with self.programd.open_file("scout", "dir/page.html") as stream:
            self.assertEqual((stream.name, stream.size, stream.content_type), ("page.html", 5, "application/octet-stream"))
            self.assertEqual(b"".join([c async for c in stream.chunks()]), b"hello")


class DownloadLengthTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_never_exceeds_or_undershoots_its_declared_length(self):
        h = await Harness.start()
        try:
            program = await h.make_program()
            state = {"size": 10, "chunks": [b"0123456789", b"SURPLUS-BYTES-THAT-WOULD-BE-THE-NEXT-RESPONSE"]}

            @contextlib.asynccontextmanager
            async def lying_open_file(slug, path):
                async def chunks():
                    for c in state["chunks"]:
                        yield c
                yield FileStream("f.bin", state["size"], "application/octet-stream", chunks())
            h.ctx.programd.backend.open_file = lying_open_file

            resp = await h.client.get(f"/api/programs/{program['id']}/file", params={"path": "f.bin"})
            self.assertEqual((resp.status, await resp.read()), (200, b"0123456789"))
            # the connection is still usable and in sync
            self.assertEqual((await h.client.get("/api/auth")).status, 200)

            state.update(size=100, chunks=[b"short"])
            resp = await h.client.get(f"/api/programs/{program['id']}/file", params={"path": "f.bin"})
            with self.assertRaises(aiohttp.ClientError):
                await resp.read()                                        # cut, not silently padded/left open
        finally:
            await h.close()


class RateLimiterTests(unittest.TestCase):
    def test_acquire_reserves_and_refusals_do_not_count(self):
        now = [1000.0]
        rl = auth.RateLimiter(limit=5, window=60, clock=lambda: now[0])
        self.assertEqual([rl.acquire("ip") for _ in range(5)], [0] * 5)
        self.assertGreater(rl.acquire("ip"), 0)
        self.assertEqual(rl.acquire("other"), 0)
        for _ in range(100):
            self.assertGreater(rl.acquire("ip"), 0)                      # hammering does not extend the lock
        now[0] += 60.5
        self.assertEqual(rl.acquire("ip"), 0)
        rl.reset("ip")
        self.assertEqual(rl.retry_after("ip"), 0)

    def test_trickle_admits_one_attempt_per_interval(self):
        now = [0.0]
        rl = auth.RateLimiter(limit=5, window=60, clock=lambda: now[0], trickle=5)
        for _ in range(5):
            self.assertEqual(rl.acquire("ip"), 0)
        wait = rl.acquire("ip")
        self.assertTrue(1 <= wait <= 6, wait)
        admitted = 0
        for _ in range(600):                                             # one minute, 10 requests a second
            now[0] += 0.1
            admitted += rl.acquire("ip") == 0
        self.assertLessEqual(admitted, 12)
        self.assertGreaterEqual(admitted, 10)

    def test_memory_is_bounded(self):
        now = [0.0]
        rl = auth.RateLimiter(limit=5, window=60, clock=lambda: now[0])
        for i in range(10_050):
            rl.acquire(f"ip{i}")
        now[0] += 61
        rl.acquire("fresh")
        self.assertLess(len(rl._hits), 100)


class LoginFloodTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        await self.h.call("POST", "/api/logout")
        self.auth: auth.Auth = self.h.ctx.auth

    async def asyncTearDown(self):
        await self.h.close()

    def _failed_logins(self) -> int:
        return self.h.ctx.db.one("SELECT COUNT(*) AS n FROM audit WHERE action='auth.login_failed'")["n"]

    async def test_concurrent_wrong_passwords_are_bounded(self):
        async def attempt(i):
            resp = await self.h.client.post("/api/login", json={"password": f"wrong password {i}"})
            await resp.read()
            return resp.status
        statuses = await asyncio.gather(*(attempt(i) for i in range(60)))
        self.assertEqual(statuses.count(401), auth.LOGIN_LIMIT)
        self.assertEqual(statuses.count(429), 60 - auth.LOGIN_LIMIT)
        self.assertEqual(self._failed_logins(), auth.LOGIN_LIMIT)        # 429s write no audit rows
        # the right password is refused while limited, with a short Retry-After (trickle, not lockout)
        resp = await self.h.client.post("/api/login", json={"password": PASSWORD})
        self.assertEqual(resp.status, 429)
        self.assertLessEqual(int(resp.headers["Retry-After"]), auth.LOGIN_TRICKLE + 1)

    async def test_requests_that_withhold_their_body_hold_a_slot(self):
        host, port = self.h.client.host, self.h.client.port
        writers = []
        try:
            for _ in range(20):
                reader, writer = await asyncio.open_connection(host, port)
                writer.write((f"POST /api/login HTTP/1.1\r\nHost: {host}:{port}\r\n"
                              "Content-Type: application/json\r\nContent-Length: 60\r\n\r\n").encode())
                await writer.drain()
                writers.append((reader, writer))
            await asyncio.sleep(0.3)
            # Only LOGIN_LIMIT of them were admitted and are parked in read_json(); the others
            # were refused on their headers alone, before any body was read.
            resp = await self.h.client.post("/api/login", json={"password": "wrong password"})
            self.assertEqual(resp.status, 429)
            replies = []
            for reader, writer in writers:
                try:
                    line = await asyncio.wait_for(reader.readline(), 0.05)
                except asyncio.TimeoutError:                 # parked: now deliver the guess
                    writer.write(json.dumps({"password": "guess guess guess guess gues"}).ljust(60).encode())
                    await writer.drain()
                    line = await asyncio.wait_for(reader.readline(), 10)
                replies.append(line.decode())
            self.assertEqual(sum(" 401 " in r for r in replies), auth.LOGIN_LIMIT)
            self.assertEqual(sum(" 429 " in r for r in replies), 20 - auth.LOGIN_LIMIT)
            self.assertEqual(self._failed_logins(), auth.LOGIN_LIMIT)
        finally:
            for _, writer in writers:
                writer.close()

    async def test_correct_password_gets_in_through_the_trickle(self):
        now = [0.0]
        self.auth.login_limiter._clock = lambda: now[0]
        for _ in range(auth.LOGIN_LIMIT):
            await self.h.call("POST", "/api/login", {"password": "wrong password"}, expect=401)
        await self.h.call("POST", "/api/login", {"password": PASSWORD}, expect=429)
        now[0] += auth.LOGIN_TRICKLE + 0.1       # the window (60 s) has NOT cleared
        await self.h.call("POST", "/api/login", {"password": PASSWORD})
        await self.h.call("GET", "/api/state")
        # success cleared the bucket
        await self.h.call("POST", "/api/logout")
        await self.h.call("POST", "/api/login", {"password": "wrong password"}, expect=401)

    async def test_password_change_has_its_own_bucket(self):
        await self.h.call("POST", "/api/login", {"password": PASSWORD})
        for _ in range(auth.LOGIN_LIMIT):        # somebody at the same address keeps failing logins
            self.assertEqual(self.auth.login_limiter.acquire("127.0.0.1"), 0)
        self.assertGreater(self.auth.login_limiter.retry_after("127.0.0.1"), 0)
        await self.h.call("POST", "/api/password", {"current": PASSWORD, "password": "new password 1"})
        # ... and failed password changes are limited per session, without touching the login bucket
        self.auth.login_limiter.reset("127.0.0.1")
        for _ in range(5):
            await self.h.call("POST", "/api/password", {"current": "nope nope", "password": "x" * 10}, expect=403)
        await self.h.call("POST", "/api/password", {"current": "new password 1", "password": "x" * 10}, expect=429)
        self.assertEqual(self.auth.login_limiter.retry_after("127.0.0.1"), 0)

    async def test_scrypt_runs_on_one_dedicated_worker_with_a_bounded_queue(self):
        self.assertIsNotNone(self.auth._scrypt_pool)
        self.assertEqual(self.auth._scrypt_pool._max_workers, 1)
        self.auth._scrypt_waiting = auth.SCRYPT_MAX_WAITING
        resp = await self.h.client.post("/api/login", json={"password": PASSWORD})
        self.assertEqual(resp.status, 503)
        self.assertIn("Retry-After", resp.headers)
        self.auth._scrypt_waiting = 0


class SetupLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_token_guesses_are_limited_and_a_weak_password_is_not_a_strike(self):
        h = await Harness.start(login=False)
        try:
            for _ in range(8):       # valid token, bad password: not an attack
                await h.call("POST", "/api/setup", {"token": TOKEN, "password": "short"}, expect=400)
            statuses = await asyncio.gather(*(
                h.call("POST", "/api/setup", {"token": f"guess-{i}", "password": PASSWORD}, expect=None)
                for i in range(20)))
            self.assertEqual(sum("Invalid setup token" in json.dumps(s) for s in statuses), 5)
            await h.call("POST", "/api/setup", {"token": TOKEN, "password": PASSWORD}, expect=429)
            h.ctx.auth.setup_limiter.reset("127.0.0.1")
            await h.call("POST", "/api/setup", {"token": TOKEN, "password": PASSWORD})
        finally:
            await h.close()


class HostPolicyTests(unittest.TestCase):
    def test_split_host(self):
        for header, want in (("127.0.0.1:7717", "127.0.0.1"), ("LocalHost", "localhost"), ("localhost.:80", "localhost"),
                             ("[::1]:7717", "::1"), ("[fe80::1]", "fe80::1"), ("Grid.Example.COM:8443", "grid.example.com")):
            self.assertEqual(hostcheck.split_host(header), want, header)
        for header in (None, "", " ", "a:b", "host:123456", "::1", "[::1", "[::1]x", "[localhost]:80", "a b",
                       "user@host", "host/path", "a,b", "x" * 400):
            self.assertIsNone(hostcheck.split_host(header), header)

    def test_default_policy(self):
        policy = hostcheck.HostPolicy("", names={"gridvm", "gridvm.local"})
        for ok in ("127.0.0.1:7717", "10.211.55.4:7717", "192.168.56.101", "[::1]:7717", "[fd00::5]:7717",
                   "localhost:7717", "LOCALHOST", "app.localhost:7717", "gridvm:7717", "GridVM.local:7717"):
            self.assertTrue(policy.allows(ok), ok)
        for bad in ("evil.example:7717", "rebind.attacker.tld", "localhost.evil.example", "gridvm.evil.example",
                    "127.0.0.1.nip.io:7717", "2130706433:7717", "0x7f.0.0.1", "127.1", "017700000001",
                    "evil.example:7717, 127.0.0.1", None, "", "[evil.example]:7717", "xlocalhost"):
            self.assertFalse(policy.allows(bad), bad)

    def test_operator_allow_list(self):
        policy = hostcheck.HostPolicy(" Grid.Example.com:8443 , https://nas.lan/ ,.corp.example, *.dev.example, bad name!,",
                                      names=set())
        for ok in ("grid.example.com", "grid.example.com:7717", "nas.lan", "a.corp.example", "x.y.dev.example:1"):
            self.assertTrue(policy.allows(ok), ok)
        for bad in ("example.com", "corp.example", "evilcorp.example", "notgrid.example.com", "bad"):
            self.assertFalse(policy.allows(bad), bad)
        self.assertEqual(hostcheck.HostPolicy(None, names=set()).exact, set())

    def test_machine_names_do_not_use_dns(self):
        names = hostcheck.machine_names()
        self.assertTrue(all(n == n.lower() and not hostcheck.is_ip_literal(n) for n in names))
        short = socket.gethostname().lower().split(".")[0]
        if short and hostcheck._NAME_RE.match(short):
            self.assertIn(short, names)
            self.assertIn(short + ".local", names)


class HostHeaderApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()

    async def asyncTearDown(self):
        await self.h.close()

    async def _get(self, path, host, **kw):
        headers = {"Host": host, **kw.pop("headers", {})}
        resp = await self.h.client.get(path, headers=headers, **kw)
        return resp.status, await resp.text(), resp

    async def test_foreign_host_is_refused_on_every_path(self):
        port = self.h.client.port
        for path in ("/", "/index.html", "/js/app.js", "/novnc/core/rfb.js", "/api/auth", "/api/state",
                     "/api/events", "/api/programs/1/vnc", "/no/such/path"):
            status, text, resp = await self._get(path, f"rebind.attacker.example:{port}")
            self.assertEqual(status, 421, path)
            self.assertNotIn("Set-Cookie", resp.headers)
            self.assertIn("CYBERTRON_ALLOWED_HOSTS", text)
        # a rebound page is "same-origin" with its own Host: this used to pass the Origin check
        evil = f"rebind.attacker.example:{port}"
        resp = await self.h.client.post("/api/login", json={"password": PASSWORD},
                                        headers={"Host": evil, "Origin": f"http://{evil}"})
        self.assertEqual(resp.status, 421)
        resp = await self.h.client.post("/api/kill", json={"on": True},
                                        headers={**H, "Host": evil, "Origin": f"http://{evil}"})
        self.assertEqual(resp.status, 421)
        self.assertEqual(self.h.runtime.calls, [])

    async def test_local_names_and_ip_literals_are_served(self):
        port = self.h.client.port
        for host in (f"127.0.0.1:{port}", f"localhost:{port}", "localhost", f"10.211.55.4:{port}", f"[::1]:{port}",
                     f"{socket.gethostname().split('.')[0]}:{port}"):
            if not hostcheck.split_host(host) or not hostcheck._NAME_RE.match(hostcheck.split_host(host)) \
                    and not hostcheck.is_ip_literal(hostcheck.split_host(host)):
                continue
            status, _, _ = await self._get("/api/auth", host)
            self.assertEqual(status, 200, host)
        # Origin must still match the (validated) Host
        await self.h.call("POST", "/api/kill", {"on": False},
                          headers={**H, "Host": f"localhost:{port}", "Origin": f"http://localhost:{port}"})
        await self.h.call("POST", "/api/kill", {"on": False},
                          headers={**H, "Host": f"localhost:{port}", "Origin": f"http://127.0.0.1:{port}"}, expect=403)

    async def test_operator_allow_list_is_honoured(self):
        self.h.ctx.host_policy.exact.add("grid.example.com")
        self.assertEqual((await self._get("/api/auth", "grid.example.com"))[0], 200)
        self.assertEqual((await self._get("/api/auth", "other.example.com"))[0], 421)

    async def test_env_var_feeds_the_policy(self):
        from cybertron.app import create_app
        old = os.environ.get(hostcheck.ENV_VAR)
        os.environ[hostcheck.ENV_VAR] = "grid.example.com, .corp.example"
        tmp = tempfile.mkdtemp(prefix="cth-")
        try:
            app = create_app(data_dir=os.path.join(tmp, "d"), web_dir=tmp, novnc_dir=tmp, fake=True,
                             runtime_factory=lambda ctx: None)
            policy = app["ctx"].host_policy
            self.assertTrue(policy.allows("grid.example.com:7717") and policy.allows("a.corp.example"))
            self.assertFalse(policy.allows("evil.example"))
            app["ctx"].db.close()
            app2 = create_app(data_dir=os.path.join(tmp, "d2"), web_dir=tmp, novnc_dir=tmp, fake=True,
                              runtime_factory=lambda ctx: None, allowed_hosts="")
            self.assertFalse(app2["ctx"].host_policy.allows("grid.example.com"))
            app2["ctx"].db.close()
        finally:
            if old is None:
                os.environ.pop(hostcheck.ENV_VAR, None)
            else:
                os.environ[hostcheck.ENV_VAR] = old
            shutil.rmtree(tmp, ignore_errors=True)


class SessionKeyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        await self.h.call("POST", "/api/logout")
        self.c = self.h.client

    async def asyncTearDown(self):
        await self.h.close()

    async def _login(self, **extra) -> dict:
        return await self.h.call("POST", "/api/login", {"password": PASSWORD, **extra})

    async def test_bound_session_needs_cookie_and_key(self):
        out = await self._login(session_key=True)
        key = out["session_key"]
        self.assertGreaterEqual(len(key), 40)
        K = {**H, auth.KEY_HEADER: key}
        # the cookie alone (all that another port on this host ever receives) is not enough
        await self.h.call("GET", "/api/state", expect=401)
        await self.h.call("POST", "/api/kill", {"on": True}, expect=401)
        await self.h.call("GET", "/api/state", headers={auth.KEY_HEADER: "wrong"}, expect=401)
        await self.h.call("GET", "/api/state", headers={auth.KEY_HEADER: key})
        await self.h.call("POST", "/api/kill", {"on": False}, headers=K)
        self.assertEqual(await self.h.call("GET", "/api/auth"), {"setup_required": False, "authenticated": False, "auth": "password"})
        self.assertEqual(await self.h.call("GET", "/api/auth", headers=K), {"setup_required": False, "authenticated": True, "auth": "password"})
        # the app shell is served on the cookie (navigations cannot send headers); it holds no data
        self.assertIn("APP", await (await self.c.get("/")).text())
        # only hashes are stored
        rows = self.h.ctx.db.q("SELECT * FROM sessions")
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["key_hash"])
        self.assertNotIn(key, json.dumps(rows))
        # the key without the cookie is nothing either
        cookie = self.c.session.cookie_jar.filter_cookies(self.c.make_url("/"))["cybertron_session"].value
        self.c.session.cookie_jar.clear()
        await self.h.call("GET", "/api/state", headers={auth.KEY_HEADER: key}, expect=401)
        await self.h.call("GET", "/api/state", headers={auth.KEY_HEADER: key, "Cookie": f"cybertron_session={cookie}"})
        # logout needs no key (a stolen cookie can at worst sign the admin out) and ends the session
        await self.h.call("POST", "/api/logout", headers={**H, "Cookie": f"cybertron_session={cookie}"})
        await self.h.call("GET", "/api/state", headers={auth.KEY_HEADER: key, "Cookie": f"cybertron_session={cookie}"}, expect=401)

    async def test_clients_that_do_not_ask_keep_cookie_sessions_unless_required(self):
        out = await self._login()
        self.assertNotIn("session_key", out)
        await self.h.call("GET", "/api/state")
        self.h.ctx.auth.require_session_key = True          # CYBERTRON_SESSION_KEY=required
        await self.h.call("GET", "/api/state", expect=401)  # old cookie-only sessions stop working
        out = await self._login()                           # and every new session is bound
        await self.h.call("GET", "/api/state", expect=401)
        await self.h.call("GET", "/api/state", headers={auth.KEY_HEADER: out["session_key"]})

    async def test_required_mode_from_environment(self):
        db = Database(":memory:")
        tmp = tempfile.mkdtemp(prefix="cta-")
        old = os.environ.get("CYBERTRON_SESSION_KEY")
        try:
            os.environ["CYBERTRON_SESSION_KEY"] = "required"
            self.assertTrue(auth.Auth(db, tmp).require_session_key)
            os.environ["CYBERTRON_SESSION_KEY"] = ""
            self.assertFalse(auth.Auth(db, tmp).require_session_key)
        finally:
            if old is None:
                os.environ.pop("CYBERTRON_SESSION_KEY", None)
            else:
                os.environ["CYBERTRON_SESSION_KEY"] = old
            shutil.rmtree(tmp, ignore_errors=True)

    async def test_setup_and_password_change_issue_keys(self):
        h = await Harness.start(login=False)
        try:
            out = await h.call("POST", "/api/setup", {"token": TOKEN, "password": PASSWORD, "session_key": True})
            K = {**H, auth.KEY_HEADER: out["session_key"]}
            await h.call("GET", "/api/state", expect=401)
            await h.call("GET", "/api/state", headers=K)
            out2 = await h.call("POST", "/api/password", {"current": PASSWORD, "password": "new password 1"}, headers=K)
            self.assertNotEqual(out2["session_key"], out["session_key"])     # stays bound, new key
            await h.call("GET", "/api/state", headers=K, expect=401)
            await h.call("GET", "/api/state", headers={auth.KEY_HEADER: out2["session_key"]})
        finally:
            await h.close()

    async def test_tickets_are_single_use_path_bound_and_short_lived(self):
        key = (await self._login(session_key=True))["session_key"]
        K = {**H, auth.KEY_HEADER: key}
        program = await self.h.call("POST", "/api/programs", {"name": "Scout", "role": "r"}, headers=K, expect=201)
        shot = f"/api/programs/{program['id']}/screenshot"
        await self.h.call("POST", "/api/ticket", {"path": shot}, expect=401)             # needs the full session
        for bad in ("/", "/index.html", "/api/login", "/api/ticket", "", 5):
            await self.h.call("POST", "/api/ticket", {"path": bad}, headers=K, expect=400)

        async def ticket(path):
            out = await self.h.call("POST", "/api/ticket", {"path": path}, headers=K)
            self.assertEqual(out["expires_in"], int(auth.TICKET_TTL))
            return out["ticket"]

        t = await ticket(shot + "?t=123")                                                # query is not part of the binding
        resp = await self.c.get(shot, params={"ticket": t, "t": "1"})
        self.assertEqual((resp.status, resp.headers["Content-Type"]), (200, "image/png"))
        self.assertEqual((await self.c.get(shot, params={"ticket": t})).status, 401)     # single use
        t = await ticket(shot)
        self.assertEqual((await self.c.get("/api/state", params={"ticket": t})).status, 401)   # other path
        self.assertEqual((await self.c.get(shot, params={"ticket": t})).status, 401)     # ... and it is spent
        t = await ticket("/api/kill")
        resp = await self.c.post("/api/kill", params={"ticket": t}, json={"on": True}, headers=H)
        self.assertEqual(resp.status, 401)                                               # GET only
        t = await ticket(shot)
        self.h.ctx.auth._tickets = {k: (v[0], v[1], v[2] - auth.TICKET_TTL - 1) for k, v in self.h.ctx.auth._tickets.items()}
        self.assertEqual((await self.c.get(shot, params={"ticket": t})).status, 401)     # expired
        # a ticket belongs to its session
        t = await ticket(shot)
        other = self.h.ctx.auth.create_session(bind=True)[0]
        self.c.session.cookie_jar.clear()
        resp = await self.c.get(shot, params={"ticket": t}, headers={"Cookie": f"cybertron_session={other}"})
        self.assertEqual(resp.status, 401)
        # outstanding tickets are bounded
        for _ in range(auth.MAX_TICKETS + 20):
            self.h.ctx.auth.issue_ticket("some-session", "/api/x")
        self.assertLessEqual(len(self.h.ctx.auth._tickets), auth.MAX_TICKETS)

    async def test_vnc_websocket_accepts_a_ticket(self):
        key = (await self._login(session_key=True))["session_key"]
        K = {**H, auth.KEY_HEADER: key}
        program = await self.h.call("POST", "/api/programs", {"name": "Scout", "role": "r"}, headers=K, expect=201)
        url = f"/api/programs/{program['id']}/vnc"
        origin = {"Origin": f"http://{self.c.host}:{self.c.port}"}
        await self.h.call("GET", url, headers=origin, expect=401)                        # cookie only
        t = (await self.h.call("POST", "/api/ticket", {"path": url}, headers=K))["ticket"]
        # authenticated: reaches the handler (503 = simulation mode has no desktops)
        await self.h.call("GET", f"{url}?ticket={t}", headers=origin, expect=503)
        await self.h.call("GET", f"{url}?ticket={t}", headers=origin, expect=401)

    async def test_old_databases_are_migrated(self):
        import sqlite3
        tmp = tempfile.mkdtemp(prefix="ctm-")
        try:
            path = os.path.join(tmp, "grid.db")
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE sessions(token_hash TEXT PRIMARY KEY, created_at TEXT, expires_at TEXT)")
            conn.execute("INSERT INTO sessions VALUES('abc', '2020', '2999-01-01T00:00:00Z')")
            conn.commit()
            conn.close()
            db = Database(path)
            self.assertEqual(db.q("SELECT token_hash, key_hash FROM sessions"), [{"token_hash": "abc", "key_hash": None}])
            db.close()
            Database(path).close()               # idempotent
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(HAVE_PEERCRED, "no peer credentials on this platform")
class VncPeerTests(unittest.IsolatedAsyncioTestCase):
    async def test_vnc_socket_served_by_another_uid_is_refused(self):
        h = await Harness.start()
        sock_dir = _sock_dir()
        try:
            program = await h.make_program()
            sock_path = os.path.join(sock_dir, "vnc.sock")
            got = []

            async def fake_xvnc(reader, writer):
                got.append(1)
                writer.write(b"RFB 003.008\n")
                with contextlib.suppress(Exception):
                    await writer.drain()
                    await reader.read(100)
                writer.close()

            server = await asyncio.start_unix_server(fake_xvnc, path=sock_path)
            hub = h.ctx.vnc
            hub.fake = False
            hub.socket_path = lambda slug: sock_path
            hub.verifier.enabled = True
            uid = [os.getuid() + 1]
            hub.verifier.expected_uid = lambda slug: uid[0]
            url = f"/api/programs/{program['id']}/vnc"
            origin = {"Origin": f"http://{h.client.host}:{h.client.port}"}
            try:
                with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
                    await h.client.ws_connect(url, headers=origin)
                self.assertEqual(cm.exception.status, 503)
                rows = h.ctx.db.q("SELECT detail FROM audit WHERE action='security.socket_peer_mismatch'")
                self.assertEqual(len(rows), 1)
                self.assertIn('"socket":"vnc"', rows[0]["detail"].replace(" ", ""))
                uid[0] = os.getuid()
                ws = await h.client.ws_connect(url, headers=origin)
                self.assertEqual((await ws.receive(timeout=5)).data, b"RFB 003.008\n")
                await ws.close()
            finally:
                server.close()
                await server.wait_closed()
        finally:
            await h.close()
            shutil.rmtree(sock_dir, ignore_errors=True)


class ProviderHeaderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()

    async def asyncTearDown(self):
        await self.h.close()

    def _stored(self, pid) -> dict:
        return json.loads(self.h.ctx.db.one("SELECT headers FROM providers WHERE id=?", (pid,))["headers"])

    async def test_header_values_are_write_only(self):
        p = await self.h.make_provider(headers={"api-key": "azure-secret-1", "X-Team": "blue"})
        self.assertEqual(p["headers"], {"api-key": "", "X-Team": ""})
        self.assertEqual(p["header_keys"], ["api-key", "X-Team"])
        for path in ("/api/providers", "/api/state"):
            blob = json.dumps(await self.h.call("GET", path))
            self.assertNotIn("azure-secret-1", blob)
            self.assertNotIn("blue", blob)
        audit = json.dumps(await self.h.call("GET", "/api/audit"))
        self.assertNotIn("azure-secret-1", audit)
        pid = p["id"]
        # the UI round-trips what it was given: blank = keep (names match case-insensitively)
        out = await self.h.call("PUT", f"/api/providers/{pid}", {"headers": {"Api-Key": "", "X-Team": "red", "X-New": "n"}})
        self.assertEqual(out["headers"], {"Api-Key": "", "X-Team": "", "X-New": ""})
        self.assertEqual(self._stored(pid), {"Api-Key": "azure-secret-1", "X-Team": "red", "X-New": "n"})
        # a header that is left out is removed; other fields do not touch headers
        await self.h.call("PUT", f"/api/providers/{pid}", {"headers": {"api-key": ""}})
        self.assertEqual(self._stored(pid), {"api-key": "azure-secret-1"})
        await self.h.call("PUT", f"/api/providers/{pid}", {"name": "Renamed"})
        self.assertEqual(self._stored(pid), {"api-key": "azure-secret-1"})
        # blank for a header that has no stored value, duplicates, and blank on create are errors
        await self.h.call("PUT", f"/api/providers/{pid}", {"headers": {"X-Other": ""}}, expect=400)
        await self.h.call("PUT", f"/api/providers/{pid}", {"headers": {"api-key": "", "API-KEY": "x"}}, expect=400)
        self.assertEqual(self._stored(pid), {"api-key": "azure-secret-1"})
        await self.h.call("POST", "/api/providers", {"name": "P", "base_url": "https://x.example/v1", "model": "m",
                                                     "headers": {"api-key": ""}}, expect=400)
        await self.h.call("PUT", f"/api/providers/{pid}", {"headers": {}})
        self.assertEqual(self._stored(pid), {})
        # the runtime still gets the real values
        await self.h.call("PUT", f"/api/providers/{pid}", {"headers": {"api-key": "k2"}})
        await self.h.call("POST", f"/api/providers/{pid}/test", {})
        self.assertEqual(self._stored(pid), {"api-key": "k2"})


if __name__ == "__main__":
    unittest.main()
