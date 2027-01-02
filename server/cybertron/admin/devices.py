"""Pairing of other machines and phones, and the encrypted listener they use (SPEC section 13.7).

The pages and the API of Cybertron have no login by default, because nobody else can reach them. So another device never
gets there: it talks to a second listener, which speaks TLS only, knows only the routes of ``add_route``, is off until the
user switches it on, and wants the token of a paired device for everything except pairing itself and web forms.

There is no certificate authority for a computer at home. Instead the device gets the fingerprint of the certificate
together with the code for pairing, and must compare it before it sends anything.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import ssl
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode

from aiohttp import web

from .. import serialize
from ..api_util import ApiError, as_bool, as_str, error_response, json_response, maintenance, path_int, read_json
from . import Feature

log = logging.getLogger("cybertron.admin.devices")

JOB_FILES = re.compile(r"/v1/work/[0-9]+/(?:files|results)/[^/]+")      # machines.py

LINK_PORT = 7718
KINDS = {"phone": "phone", "machine": "machine"}
CODE_SECONDS = 600
WAIT_SECONDS = 600              # a device that nobody confirms is forgotten
MAX_DEVICES = 50
MAX_BODY = 64 * 1024
MAX_REQUESTS = 200              # at the same time, for all devices together
MAX_STRANGERS = 40              # of them: without a token (pairing and web forms), so that the others keep their places
STRANGER_SECONDS = 20.0         # for the whole request of one of these
MAX_CONNECTIONS = 300           # the files of this process also serve the pages
SILENT_SECONDS = 15.0           # a connection that has not asked for anything by then is closed
TRIES, TRIES_SECONDS = 20, 60.0 # wrong codes from one address
ONLINE_SECONDS = 90.0
ADDRESS_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|[0-9A-Fa-f:]{2,45}")


def link_port() -> int:
    """gridctl (link_port) closes the same one for programs."""
    return LINK_PORT + 1 if os.environ.get("CYBERTRON_PORT", "").strip() == str(LINK_PORT) else LINK_PORT


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


class _Site(web.TCPSite):
    """With a short time for the TLS greeting: asyncio waits a minute for somebody who says nothing."""
    __slots__ = ("_where",)

    def __init__(self, runner: web.AppRunner, host: str | None, port: int, context: ssl.SSLContext):
        super().__init__(runner, host, port, ssl_context=context)
        self._where = (host, port, context)

    async def start(self) -> None:
        await web.BaseSite.start(self)
        host, port, context = self._where
        self._server = await asyncio.get_running_loop().create_server(
            self._runner.server, host, port, ssl=context, backlog=64, ssl_handshake_timeout=10)


def new_code() -> str:
    """130 random bits that a person could still type."""
    return base64.b32encode(secrets.token_bytes(17)).decode("ascii")[:26]


class Devices(Feature):
    name = "devices"
    SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_devices(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, name TEXT, token_hash TEXT, status TEXT,
    number TEXT, info TEXT, created_at TEXT, last_seen TEXT)"""

    def __init__(self, admin: Any):
        super().__init__(admin)
        self._routes: list[tuple[str, str, Callable[[web.Request], Awaitable[web.StreamResponse]]]] = []
        self._runner: web.AppRunner | None = None
        self._problem = ""
        self._switch = asyncio.Lock()
        self._codes: dict[str, tuple[str, float]] = {}      # kind -> (hash, until): one code of each kind at a time
        self._wrong: dict[str, list[float]] = {}
        self._seen: dict[int, float] = {}
        self._waiting_since: dict[int, float] = {}
        self._open = self._strangers = 0
        self._spoke: set = set()                            # connections that have asked for something
        self._came: dict = {}
        self._watch: asyncio.Task | None = None
        self._fingerprint: str | None = None
        self.host: str | None = None                        # every address of this computer
        self.port = link_port()
        self.add_route("POST", "/v1/pair", self._pair)
        self.add_route("GET", "/v1/me", self._me)

    # -- settings --------------------------------------------------------------------------------
    def settings(self) -> dict:
        kept = serialize.loads(self.db.get_setting("admin_devices"), {})
        kept = kept if isinstance(kept, dict) else {}
        address = kept.get("address")
        return {"on": kept.get("on") is True, "address": address if isinstance(address, str) and ADDRESS_RE.fullmatch(address) else ""}

    def status(self) -> dict:
        return {**self.settings(), "port": self.port, "running": self._runner is not None, "problem": self._problem,
                "fingerprint": self._fingerprint or ""}

    def url(self, path: str) -> str:
        """The address for other devices, or "" as long as the user has not said what this computer is called."""
        address = self.settings()["address"]
        return "https://%s:%d%s" % ("[%s]" % address if ":" in address else address, self.port, path) if address else ""

    # -- life ------------------------------------------------------------------------------------
    async def start(self) -> None:
        self.db.x("DELETE FROM admin_devices WHERE status='waiting'")       # their time is not known any more
        if self.settings()["on"]:
            await self._listen()

    async def close(self) -> None:
        await self._silence()

    def add_route(self, method: str, path: str, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> None:
        """Only while the features are being made. The handler itself asks ``authenticate``."""
        self._routes.append((method, path, handler))

    async def _listen(self) -> None:
        async with self._switch:
            if self._runner is not None:
                return
            runner = None
            try:
                context = await self._context()
                app = web.Application(middlewares=[self._guard], client_max_size=MAX_BODY)
                for method, path, handler in self._routes:
                    app.router.add_route(method, path, handler)
                runner = web.AppRunner(app, access_log=None, handle_signals=False, shutdown_timeout=2.0)
                await runner.setup()
                await _Site(runner, self.host, self.port, context).start()
                self._runner, self._problem, self.port = runner, "", runner.addresses[0][1]
                self._watch = self.admin.spawn(self._close_silent(runner), "link-connections")
            except (OSError, ssl.SSLError, asyncio.TimeoutError) as exc:
                log.warning("the listener for other devices could not start: %s", exc)
                self._problem = ("Another program on this computer uses port %d." % self.port if isinstance(exc, OSError) and exc.errno in (48, 98)
                                 else "The encrypted listener could not start. Look at the log of the server.")
                if runner is not None:
                    await runner.cleanup()

    async def _silence(self) -> None:
        async with self._switch:
            runner, self._runner = self._runner, None
            watch, self._watch = self._watch, None
            if watch is not None:
                watch.cancel()
            if runner is not None:
                self._hang_up(None)
                await runner.cleanup()

    async def _close_silent(self, runner: web.AppRunner) -> None:
        while True:
            await asyncio.sleep(3)
            self.sweep(runner)

    def sweep(self, runner: web.AppRunner) -> None:
        now = time.monotonic()
        there = runner.server.connections if runner.server else []
        self._spoke &= set(there)
        self._came = {c: since for c, since in self._came.items() if c in there}
        silent = [c for c in there if c not in self._spoke]
        for connection in silent:
            self._came.setdefault(connection, now)
        silent.sort(key=lambda c: self._came[c])
        too_many = len(there) - MAX_CONNECTIONS
        for at, connection in enumerate(silent):
            if (at < too_many or now - self._came[connection] > SILENT_SECONDS) and connection.transport is not None:
                connection.transport.abort()

    def _hang_up(self, device_id: int | None) -> None:
        """Streams that are open end at once: for one device, or for all."""
        for feature in self.admin.features:
            hook = getattr(feature, "device_gone", None)
            if hook is not None:
                hook(device_id)

    # -- the certificate ---------------------------------------------------------------------------
    async def _context(self) -> ssl.SSLContext:
        folder = Path(self.ctx.data_dir) / "link"
        cert, key = folder / "cert.pem", folder / "key.pem"
        if not (cert.is_file() and key.is_file()):
            await self._make_certificate(folder, cert, key)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        self._fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text("ascii"))).hexdigest()
        return context

    async def _make_certificate(self, folder: Path, cert: Path, key: Path) -> None:
        folder.mkdir(mode=0o700, exist_ok=True)
        folder.chmod(0o700)
        new_cert, new_key = folder / "new-cert.pem", folder / "new-key.pem"
        proc = await asyncio.create_subprocess_exec(
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-sha256", "-days", "7300",
            "-subj", "/CN=cybertron", "-addext", "subjectAltName=DNS:cybertron", "-keyout", str(new_key), "-out", str(new_cert),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), 30)
        finally:
            if proc.returncode is None:
                proc.kill()
        if proc.returncode != 0:
            raise OSError("openssl failed: %s" % err.decode("utf-8", "replace")[-300:])
        new_key.chmod(0o600)
        os.replace(new_key, key)
        os.replace(new_cert, cert)

    # -- every request of a device -------------------------------------------------------------------
    @web.middleware
    async def _guard(self, request: web.Request, handler: Callable) -> web.StreamResponse:
        if self._open >= MAX_REQUESTS:
            return error_response(503, "Too many requests at the same time.")
        copying = maintenance(self.ctx)
        # As in the browser, the kill switch ends the copying. The files of a job go on: they are not in the database.
        if copying and request.path != "/v1/kill" and not JOB_FILES.fullmatch(request.path):
            return error_response(503, "Cybertron is tidying its data file. Try again in a few minutes.")
        if not copying and not self.admin.may_write():
            return error_response(503, "Cybertron is being upgraded. Try again in a few minutes.")
        if self._blocked(request.remote or ""):
            return error_response(429, "Too many wrong tries. Wait a minute.")
        stranger = request.path == "/v1/pair" or request.path.startswith("/hook/")
        if stranger and self._strangers >= MAX_STRANGERS:
            return error_response(503, "Too many requests at the same time.")
        self._spoke.add(request.protocol)
        self._open += 1
        self._strangers += stranger
        try:
            answer = await (asyncio.wait_for(handler(request), STRANGER_SECONDS) if stranger else handler(request))
        except ApiError as exc:
            answer = error_response(exc.status, exc.message, exc.headers, exc.code)
        except web.HTTPException as exc:
            answer = error_response(exc.status, "Not found." if exc.status == 404 else "This request is not allowed.")
        except asyncio.TimeoutError:
            answer = error_response(408, "This took too long.")
        except ConnectionResetError:                # the device has hung up
            answer = error_response(400, "The connection ended.")
        except Exception:
            log.exception("a request of another device failed")
            answer = error_response(500, "Something went wrong.")
        finally:
            self._open -= 1
            self._strangers -= stranger
        if not answer.prepared:
            answer.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Server": "cybertron"})
        return answer

    def _blocked(self, address: str) -> bool:
        now = time.monotonic()
        tries = [t for t in self._wrong.get(address, []) if now - t < TRIES_SECONDS]
        if tries:
            self._wrong[address] = tries
        else:
            self._wrong.pop(address, None)
        return len(tries) >= TRIES

    def wrong_try(self, request: web.Request) -> None:
        if len(self._wrong) > 5000:
            self._wrong.clear()
        self._wrong.setdefault(request.remote or "", []).append(time.monotonic())

    def authenticate(self, request: web.Request, kind: str, waiting: bool = False) -> dict:
        """The paired device behind this request. Raises ApiError."""
        scheme, _, rest = request.headers.get("Authorization", "").partition(" ")
        number, _, token = rest.strip().partition(".")
        row = self.device(int(number)) if scheme.lower() == "bearer" and re.fullmatch(r"[0-9]{1,15}", number) else None
        # Compared also when there is no such device, so that the time says nothing.
        right = hmac.compare_digest(digest(token), row["token_hash"] if row else digest("nobody" + token))
        if row is None or not right or (kind and row["kind"] != kind):
            raise ApiError(401, "This device is not paired with Cybertron, or it was removed.", code="unpaired")
        if row["status"] != "active" and not waiting:
            raise ApiError(403, "Confirm this device in Cybertron first.", code="waiting")
        self._saw(row["id"])
        return row

    def _saw(self, device_id: int) -> None:
        now = time.monotonic()
        last = self._seen.get(device_id)
        self._seen[device_id] = now
        if (last is None or now - last > 60) and not maintenance(self.ctx):       # a phone that stays connected must not end the copying
            self.db.x("UPDATE admin_devices SET last_seen=? WHERE id=?", (serialize.now_iso(), device_id))

    def online(self, device_id: int) -> bool:
        return device_id in self._seen and time.monotonic() - self._seen[device_id] < ONLINE_SECONDS

    def device(self, device_id: int) -> dict | None:
        self._forget_waiting()
        return self.db.one("SELECT * FROM admin_devices WHERE id=?", (device_id,))

    def list(self, kind: str) -> list[dict]:
        self._forget_waiting()
        return self.db.q("SELECT * FROM admin_devices WHERE kind=? ORDER BY id", (kind,))

    def set_info(self, device_id: int, info: dict) -> None:
        self.db.x("UPDATE admin_devices SET info=? WHERE id=?", (json.dumps(info)[:4000], device_id))

    def public(self, row: dict) -> dict:
        info = serialize.loads(row["info"], {})
        return {"id": row["id"], "kind": row["kind"], "name": row["name"], "status": row["status"], "number": row["number"] if row["status"] == "waiting" else None,
                "info": info if isinstance(info, dict) else {}, "created_at": row["created_at"], "last_seen": row["last_seen"], "online": self.online(row["id"])}

    def _forget_waiting(self) -> None:
        if maintenance(self.ctx):
            return
        now = time.monotonic()
        for device_id, since in list(self._waiting_since.items()):
            if now - since > WAIT_SECONDS:
                del self._waiting_since[device_id]
                self.db.x("DELETE FROM admin_devices WHERE id=? AND status='waiting'", (device_id,))

    # -- what a device that is not paired yet can do ----------------------------------------------------
    async def _pair(self, request: web.Request) -> web.Response:
        body = await read_json(request)
        kind = as_str(body, "kind", max_len=20, required=True)
        code = as_str(body, "code", max_len=64, required=True).upper().replace("-", "").replace(" ", "")
        name = " ".join("".join(c if c.isprintable() else " " for c in as_str(body, "name", max_len=60, required=True)).split())
        kept, until = self._codes.get(kind, ("", 0.0))
        if not hmac.compare_digest(digest(code), kept or digest("none" + code)) or time.monotonic() > until:
            self.wrong_try(request)
            raise ApiError(403, "This code is wrong or too old. Make a new one in Cybertron.")
        if not name:
            raise ApiError(400, "name is required")
        if self.db.one("SELECT COUNT(*) AS n FROM admin_devices")["n"] >= MAX_DEVICES:
            raise ApiError(409, "There are %d devices already. Remove one first." % MAX_DEVICES)
        del self._codes[kind]                       # it works once
        token, number = secrets.token_urlsafe(32), "%06d" % secrets.randbelow(1_000_000)
        device_id = self.db.x("INSERT INTO admin_devices(kind, name, token_hash, status, number, info, created_at, last_seen) VALUES(?,?,?,?,?,?,?,?)",
                              (kind, name, digest(token), "waiting", number, "{}", serialize.now_iso(), None))
        self._waiting_since[device_id] = time.monotonic()
        self.admin.log("device:%d" % device_id, "devices.asked", {"device": device_id, "kind": kind, "name": name, "address": request.remote})
        self._tell()
        return json_response({"device_id": device_id, "token": "%d.%s" % (device_id, token), "number": number, "status": "waiting"}, status=201)

    async def _me(self, request: web.Request) -> web.Response:
        """For a device that waits for the user's confirmation."""
        row = self.authenticate(request, "", waiting=True)
        return json_response({"device_id": row["id"], "name": row["name"], "kind": row["kind"], "status": row["status"]})

    # -- the pages ---------------------------------------------------------------------------------
    def _tell(self) -> None:
        self.ctx.events.publish("admin.devices", {})

    def routes(self, router: Any) -> None:
        router.add_get("/api/admin/devices", self.get_devices)
        router.add_put("/api/admin/devices/settings", self._settings)
        router.add_post("/api/admin/devices/code", self._code)
        router.add_post(r"/api/admin/devices/{id:\d+}/confirm", self._confirm)
        router.add_delete(r"/api/admin/devices/{id:\d+}", self._delete)

    async def get_devices(self, request: web.Request) -> web.Response:
        return json_response({"link": self.status(), "devices": [self.public(row) for kind in KINDS for row in self.list(kind)]})

    async def _settings(self, request: web.Request) -> web.Response:
        body, now = await read_json(request), self.settings()
        address = as_str(body, "address", max_len=253, default=now["address"])
        if address and not ADDRESS_RE.fullmatch(address):
            raise ApiError(400, "Write only the name or the number of this computer, such as 192.168.1.20, without https:// and without a port.")
        new = {"on": as_bool(body, "on", default=now["on"]), "address": address}
        if new != now:
            self.db.set_setting("admin_devices", json.dumps(new))
            self.admin.log("user", "devices.settings", new)
        await (self._listen() if new["on"] else self._silence())
        if not new["on"]:
            self._codes.clear()
        self._tell()
        return json_response({"link": self.status()})

    async def _code(self, request: web.Request) -> web.Response:
        kind = as_str(await read_json(request), "kind", max_len=20, required=True)
        if kind not in KINDS:
            raise ApiError(400, "kind must be phone or machine")
        if self._runner is None:
            raise ApiError(409, "Switch on the connection for other devices first.")
        address = self.settings()["address"]
        if not address:
            raise ApiError(409, "Say first how other devices reach this computer.")
        code = new_code()
        self._codes[kind] = (digest(code), time.monotonic() + CODE_SECONDS)
        self.admin.log("user", "devices.code", {"kind": kind})
        link = "cybertron://pair?" + urlencode({"address": address, "port": self.port, "kind": kind, "code": code, "certificate": self._fingerprint})
        return json_response({"code": code, "link": link, "seconds": CODE_SECONDS, "fingerprint": self._fingerprint}, status=201)

    def _row(self, request: web.Request) -> dict:
        row = self.device(path_int(request, "id"))
        if row is None:
            raise ApiError(404, "This device is not paired any more.")
        return row

    async def _confirm(self, request: web.Request) -> web.Response:
        row = self._row(request)
        if row["status"] == "waiting":
            self.db.x("UPDATE admin_devices SET status='active' WHERE id=?", (row["id"],))
            self._waiting_since.pop(row["id"], None)
            self.admin.log("user", "devices.confirmed", {"device": row["id"], "kind": row["kind"], "name": row["name"]})
            self._tell()
        return json_response({"device": self.public(self.device(row["id"]))})

    async def _delete(self, request: web.Request) -> web.Response:
        row = self._row(request)
        self.remove(row, "user")
        return json_response({"ok": True})

    def remove(self, row: dict, actor: str) -> None:
        """From this moment on its token opens nothing, and what is open ends."""
        self.db.x("DELETE FROM admin_devices WHERE id=?", (row["id"],))
        self._seen.pop(row["id"], None)
        self._waiting_since.pop(row["id"], None)
        self._hang_up(row["id"])
        self.admin.log(actor, "devices.removed", {"device": row["id"], "kind": row["kind"], "name": row["name"]})
        self._tell()
