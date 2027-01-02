"""Forwarding of flight recorder events to a log collector (SPEC section 13.2): RFC 5424 messages over TLS, RFC 5425.

Syslog has no receipt. A line that was written to the connection can still be lost when the connection breaks, so a
line stays in the queue until the other machine has confirmed the bytes (TCP does) and the connection has lived on for
SETTLE seconds, and is sent again after a break. A collector can therefore get a line twice; every event has an id
(``uid``) to tell. Only what a collector took in and lost by itself is gone.

There is no unencrypted way (no UDP, no plain TCP): anyone on the network could read and forge the lines.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import random
import re
import secrets
import socket
import ssl
import struct
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any

from cybertron_common import hostgpu
from cybertron_common.toolspecs import TOOL_CLASS

from .. import __version__, secret_requests, serialize, team_tools
from ..api_util import ApiError, as_bool, as_int, as_str, json_response, read_json
from ..tools_server import SERVER_TOOL_NAMES
from . import Feature, machines

log = logging.getLogger("cybertron.admin.syslog")

SETTING = "admin_syslog"
CATEGORIES = ("security", "admin", "runs")
DEFAULTS: dict = {"on": False, "host": "", "port": 6514, "verify": True, "contents": False, "categories": list(CATEGORIES),
                  "max_mb": 50, "ca": "", "cert": "", "key": ""}
LIMITS = {"port": (1, 65535), "max_mb": (1, 1000)}
MAX_PEM = 64 * 1024
MAX_LINE = 8192                 # bytes of one message; RFC 5425 wants receivers to take 8192
SETTLE = 5.0                    # a connection that lives this long after a line has most likely delivered it
CONNECT_SECONDS = 10.0
RETRY = (2.0, 300.0)
IDLE_CLOSE = 600.0
STUCK = 60.0                    # nothing was confirmed for so long: the other side is gone, whatever the system says
BATCH = 100
SD = "cybertron@32473"          # 32473: the number RFC 5612 sets aside for examples; Cybertron has none of its own
FACILITY = {"security": 10, "admin": 13, "runs": 16}        # authpriv, log audit, local0
_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,252}[A-Za-z0-9])?|[0-9A-Fa-f:]{2,45}")
_SAFE_NAME = re.compile(r"[^\x21-\x7e]")
MAX_VALUE = 256                 # bytes of one value, so that a long one cannot push the rest out of the line
KNOWN_TOOLS = frozenset({*TOOL_CLASS, *SERVER_TOOL_NAMES, *machines.TOOL_NAMES, *team_tools.TEAM_TOOL_NAMES, *hostgpu.TOOLS, secret_requests.NAME, "model_call"})
WHAT = frozenset({"blocked", "deleted", "failed", "made", "proposed", "restored"})


# -- messages ------------------------------------------------------------------------------------
def _name(text: Any, limit: int) -> str:
    """A header field: printable ASCII without spaces, or "-"."""
    return _SAFE_NAME.sub("_", str(text or ""))[:limit] or "-"


def clean(text: Any) -> str:
    """One line. A line break or an escape sequence in a file name must not be able to pass for a message of its own."""
    return "".join(ch if ch.isprintable() else "\\u%04x" % ord(ch) for ch in str(text))


def _param(name: str, value: Any) -> str:
    text = clean(value).encode("utf-8", "replace")[:MAX_VALUE].decode("utf-8", "ignore")
    for ch in '\\"]':
        text = text.replace(ch, "\\" + ch)
    return '%s="%s"' % (name, text)


def severity(event: dict) -> int:
    if event.get("status") in ("error", "failed", "interrupted"):
        return 3
    if event.get("status") in ("denied", "expired", "cancelled", "max_steps", "stopped"):
        return 4
    return 5 if event.get("category") == "security" else 6


def _tool(name: Any) -> str:
    """The name of a tool. Those of MCP servers are chosen by others and models make names up, so they are content."""
    if not name:
        return ""
    return str(name) if name in KNOWN_TOOLS else "mcp" if str(name).startswith("mcp__") else "other"


def plain_text(event: dict) -> str:
    """What happened, without any content: no command, path, question, answer or name that a user or model has typed."""
    detail = event.get("detail") or {}
    kind = event.get("kind")
    name = _tool(detail.get("name"))
    words = {"run_started": "Run started", "run_ended": "Run ended", "model_call": "Model call", "tool": "Tool " + name, "file": "File changed by " + name,
             "approval": "Approval for " + name, "question": "Question to the user", "answer": "Answer of the user",
             "change": "Change: %s" % (detail.get("action") or ""), "test": "Test event from Cybertron",
             "dropped": "%s older events were dropped, because the queue for the log collector was full" % detail.get("count")}
    text = words.get(str(kind), "%s %s" % (str(kind or "event").capitalize(), detail["what"] if detail.get("what") in WHAT else "")).strip()
    return text + (" (%s)" % event["status"] if event.get("status") else "")


def message(event: dict, hostname: str, contents: bool) -> bytes:
    """One RFC 5424 message, without the length in front of it."""
    pri = FACILITY.get(event.get("category"), 16) * 8 + severity(event)
    params = [_param("uid", event.get("uid") or "")]
    for key in ("category", "program", "program_id", "run_id", "actor", "status", "ms", "tokens_in", "tokens_out", "cost"):
        value = event.get(key)
        if value not in (None, "", 0) or (key == "cost" and value == 0.0 and event.get("kind") == "model_call"):
            params.append(_param(key, value))
    detail = event.get("detail") or {}
    if event.get("kind") in ("tool", "file", "approval") and detail.get("name"):
        params.append(_param("tool", _tool(detail["name"])))
    if event.get("kind") == "change" and detail.get("action"):
        params.append(_param("action", detail["action"]))
    if detail.get("what") in WHAT:
        params.append(_param("what", detail["what"]))
    text = plain_text(event)
    if contents:
        text = "%s: %s %s" % (text, event.get("title") or "", json.dumps(detail, ensure_ascii=False, separators=(",", ":")))
    head = "<%d>1 %s %s cybertron %d %s [%s %s] " % (             # always far below MAX_LINE: only the text is cut
        pri, _name(event.get("at"), 32), _name(hostname, 255), os.getpid(), _name(event.get("kind"), 32), SD, " ".join(params))
    raw = head.encode("utf-8", "replace") + b"\xef\xbb\xbf" + clean(text).encode("utf-8", "replace")
    if len(raw) > MAX_LINE:
        raw = raw[:MAX_LINE - 3].decode("utf-8", "ignore").encode("utf-8") + b"..."
    return raw


def frame(raw: bytes) -> bytes:
    """RFC 5425: the number of bytes, a space, and the message. Line breaks do not separate messages here."""
    return b"%d %s" % (len(raw), raw)


# -- TLS -----------------------------------------------------------------------------------------
def make_context(cfg: dict) -> ssl.SSLContext:
    """TLS 1.3 when the other side can, 1.2 otherwise. Raises ValueError with a text for the user."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if cfg.get("verify", True):
        try:
            if cfg.get("ca"):
                context.load_verify_locations(cadata=cfg["ca"])
            else:
                context.load_default_certs(ssl.Purpose.SERVER_AUTH)
        except (ssl.SSLError, ValueError):
            raise ValueError("The certificate of the collector's authority cannot be read. It must be PEM text.") from None
    else:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if cfg.get("cert"):
        # OpenSSL takes the pair from a file only. It is private, and gone before anything else happens.
        fd, path = tempfile.mkstemp(prefix="cybertron-syslog-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="ascii", errors="replace") as out:
                out.write(cfg["cert"].strip() + "\n" + (cfg.get("key") or "").strip() + "\n")
            context.load_cert_chain(path, password=lambda: "")
        except (ssl.SSLError, OSError, ValueError):
            raise ValueError("The client certificate and its key do not fit together, or the key has a password.") from None
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)
    return context


def explain(exc: BaseException, cfg: dict) -> str:
    """Why it did not work, in plain words."""
    where = "%s, port %s" % (cfg.get("host"), cfg.get("port"))
    if isinstance(exc, ValueError) and not isinstance(exc, ssl.SSLError):
        return str(exc)
    if isinstance(exc, ssl.SSLCertVerificationError):
        if exc.verify_code in (62, 64):
            return ("The collector at %s answered, but its certificate is for another name. Use the name that is in the certificate." % where)
        if exc.verify_code == 10:
            return "The certificate of the collector at %s has expired." % where
        return ("The collector at %s answered, but its certificate is not trusted here. Add the certificate of the authority that "
                "issued it." % where)
    if isinstance(exc, ssl.SSLError):
        if "CERTIFICATE_REQUIRED" in str(exc).upper() or "HANDSHAKE_FAILURE" in str(exc).upper() or "BAD_CERTIFICATE" in str(exc).upper():
            return "The collector at %s did not accept the connection. It may want a client certificate, or another one." % where
        return "No encrypted connection to %s was possible. Is this the port for syslog over TLS?" % where
    if isinstance(exc, socket.gaierror):
        return "The name %s was not found." % cfg.get("host")
    if isinstance(exc, ConnectionRefusedError) or "Connect call failed" in str(exc):      # the latter: several addresses, all in vain
        return "Nothing answers at %s. Is the collector running, and is this the right port?" % where
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "%s did not answer in time. A firewall may be in the way." % where
    return "The connection to %s broke off." % where


def _watch(sock: Any) -> None:
    """Let the system notice when the other machine is gone without a word."""
    with contextlib.suppress(OSError, AttributeError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for option, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3), ("TCP_USER_TIMEOUT", 30_000)):
            if hasattr(socket, option):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)


def unconfirmed(writer: Any) -> int:
    """Bytes the other machine has not confirmed: in our own buffers, or in those of the system."""
    transport = writer.transport
    waiting = transport.get_write_buffer_size()
    below = getattr(getattr(transport, "_ssl_protocol", None), "_transport", None)       # under the encryption
    if below is not None:
        waiting += below.get_write_buffer_size()
    sock = writer.get_extra_info("socket")
    try:
        if sys.platform.startswith("linux"):
            waiting += struct.unpack("i", fcntl.ioctl(sock.fileno(), 0x5411, b"\0" * 4))[0]     # SIOCOUTQ
        elif sys.platform == "darwin":
            waiting += sock.getsockopt(socket.SOL_SOCKET, 0x1024)                               # SO_NWRITE
    except (OSError, AttributeError, struct.error):
        pass                            # closed already; the reader notices
    return waiting


class Syslog(Feature):
    name = "syslog"
    SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_syslog_queue(id INTEGER PRIMARY KEY AUTOINCREMENT, line BLOB, more BLOB, size INTEGER)"""

    def __init__(self, admin: Any):
        super().__init__(admin)
        self._cfg: dict | None = None
        self._wake = asyncio.Event()
        self._changed = asyncio.Event()
        self._writer: asyncio.StreamWriter | None = None
        self._sending = False
        self._totals: list[int] | None = None   # lines and bytes in the queue; None: not counted yet
        self._last_error = ""
        self._last_sent = ""
        self._pause = RETRY[0]
        self._dropped = 0                       # not reported to the collector yet
        self.hostname = _name(socket.gethostname(), 255)
        self.settle, self.retry = SETTLE, RETRY         # shorter in tests

    # -- settings --------------------------------------------------------------------------------
    def config(self) -> dict:
        if self._cfg is None:
            stored = serialize.loads(self.db.get_setting(SETTING), {})
            self._cfg = {**DEFAULTS, **{k: v for k, v in stored.items() if k in DEFAULTS}} if isinstance(stored, dict) else dict(DEFAULTS)
        return self._cfg

    def secrets(self) -> list[str]:
        key = self.config()["key"]
        # The lines of the key's middle too: a piece of it is as bad as all of it.
        return [key, *[line for line in key.splitlines() if "-----" not in line]] if key else []

    def wants(self, category: str) -> bool:
        cfg = self.config()
        return bool(cfg["on"] and cfg["host"] and category in cfg["categories"])

    # -- the queue -------------------------------------------------------------------------------
    def take(self, event: dict) -> None:
        """Called by the recorder for every event, after secrets were hidden."""
        cfg = self.config()
        if self.wants(event.get("category") or "") and self.admin.may_write():
            event = {**event, "uid": secrets.token_hex(8)}
            self._put(message(event, self.hostname, False), message(event, self.hostname, True) if cfg["contents"] else None)
            self._wake.set()

    def queued(self) -> tuple[int, int]:
        if self._totals is None:
            row = self.db.one("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS size FROM admin_syslog_queue") or {}
            self._totals = [int(row.get("n") or 0), int(row.get("size") or 0)]
        return self._totals[0], self._totals[1]

    def _put(self, raw: bytes, more: bytes | None = None) -> None:
        """``more``: the same line with its contents. Both are kept, so that the contents can still be taken back."""
        size = len(raw) + len(more or b"") + 40
        count, used = self.queued()
        cap = self.config()["max_mb"] * 1024 * 1024
        gone = 0
        self._totals = None                     # counted again when this is cut off
        with self.db.tx():
            while used + size > cap:
                rows = self.db.q("SELECT id, size FROM admin_syslog_queue ORDER BY id LIMIT 50")
                if not rows:
                    break
                for row in rows:
                    self.db.x("DELETE FROM admin_syslog_queue WHERE id=?", (row["id"],))
                    used -= row["size"]
                    gone += 1
                    if used + size <= cap:
                        break
            self.db.x("INSERT INTO admin_syslog_queue(line, more, size) VALUES(?,?,?)", (raw, more, size))
        self._totals = [count - gone + 1, used + size]
        if gone:
            first, self._dropped = not self._dropped, self._dropped + gone      # counted first: the entry comes back here
            self._save_dropped()
            if first:                           # once per outage, not once per event
                self.admin.log("system", "syslog.queue_full", {"limit_mb": self.config()["max_mb"]})

    def _save_dropped(self) -> None:
        self.db.set_setting("admin_syslog_dropped", str(self._dropped) if self._dropped else None)

    def _report_dropped(self) -> None:
        """Tell the collector how many lines it will never see, as soon as there is a connection."""
        if self._dropped and self.admin.may_write():
            count, self._dropped = self._dropped, 0
            self._save_dropped()
            event = {"uid": secrets.token_hex(8), "at": serialize.now_iso(), "kind": "dropped", "category": "security", "status": "",
                     "detail": {"count": count}}
            self._put(message(event, self.hostname, False))
            self.admin.log("system", "syslog.events_dropped", {"count": count})

    # -- sending ---------------------------------------------------------------------------------
    async def start(self) -> None:
        with contextlib.suppress(ValueError):
            self._dropped = int(self.db.get_setting("admin_syslog_dropped") or 0)
        self.admin.spawn(self._loop(), "syslog")

    async def close(self) -> None:
        await self._disconnect()

    async def _disconnect(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 2)

    async def _connect(self, cfg: dict) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        context = await asyncio.to_thread(make_context, cfg)
        found = await asyncio.wait_for(asyncio.open_connection(
            cfg["host"], cfg["port"], ssl=context, server_hostname=cfg["host"], ssl_handshake_timeout=CONNECT_SECONDS), CONNECT_SECONDS)
        _watch(found[1].get_extra_info("socket"))
        return found

    async def _loop(self) -> None:
        self._pause = self.retry[0]
        while True:
            cfg = self.config()
            if not (cfg["on"] and cfg["host"]) or not self.queued()[0]:
                self._wake.clear()
                if not (self.config()["on"] and self.queued()[0]):
                    await self._wake.wait()
                continue
            self._changed.clear()
            try:
                await self._session(cfg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._last_error:
                    log.warning("the log collector cannot be reached: %s", exc.__class__.__name__)
                self._last_error = explain(exc, cfg)
                self._tell()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), self._pause * random.uniform(0.8, 1.2))
                self._pause = min(self.retry[1], self._pause * 2)
            finally:
                await self._disconnect()

    async def _session(self, cfg: dict) -> None:
        """One connection, for as long as it lives and is needed."""
        reader, self._writer = await self._connect(cfg)
        writer = self._writer
        ended = asyncio.ensure_future(self._until_end(reader))
        sent: list[tuple[int, float, int]] = []         # (highest id, when, bytes up to it), not removed from the queue yet
        last, idle_since, total = 0, time.monotonic(), 0
        try:
            self._report_dropped()
            while not self._changed.is_set():
                rows = self.db.q("SELECT id, line, more FROM admin_syslog_queue WHERE id>? ORDER BY id LIMIT ?", (last, BATCH))
                if rows and not self.admin.may_write():
                    await asyncio.sleep(1)          # an upgrade works on the database; what is sent now would be sent again
                    continue
                if rows:
                    for row in rows:
                        raw = frame(bytes(row["more"] if row["more"] is not None and cfg["contents"] else row["line"]))
                        writer.write(raw)
                        total += len(raw)
                    await asyncio.wait_for(writer.drain(), 30)
                    last = rows[-1]["id"]
                    sent.append((last, time.monotonic(), total))
                    idle_since = time.monotonic()
                if ended.done():
                    raise ended.exception() or ConnectionResetError("closed by the collector")
                while sent and time.monotonic() - sent[0][1] >= self.settle and self.admin.may_write():
                    # Encrypted bytes are more than plain ones, so this errs on the side of sending twice.
                    if total - sent[0][2] < unconfirmed(writer):
                        if time.monotonic() - sent[0][1] > STUCK:
                            raise asyncio.TimeoutError
                        break
                    self._settled(sent.pop(0)[0])
                if not sent and time.monotonic() - idle_since > IDLE_CLOSE:
                    return
                if not rows:
                    self._wake.clear()
                    waits = {asyncio.ensure_future(self._wake.wait()), asyncio.ensure_future(self._changed.wait())}
                    await asyncio.wait({*waits, ended}, timeout=self.settle / 4 if sent else 60, return_when=asyncio.FIRST_COMPLETED)
                    for wait in waits:
                        wait.cancel()
        finally:
            ended.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ended

    @staticmethod
    async def _until_end(reader: asyncio.StreamReader) -> None:
        """A collector sends nothing. What comes is thrown away; the end, or an alert of TLS, is what matters."""
        while await reader.read(4096):
            pass

    def _settled(self, last: int) -> None:
        count, used = self.queued()
        with self.db.tx():
            row = self.db.one("SELECT COALESCE(SUM(size), 0) AS size FROM admin_syslog_queue WHERE id<=?", (last,)) or {"size": 0}
            gone = self.db.x("DELETE FROM admin_syslog_queue WHERE id<=?", (last,))
        self._totals, self._pause = [count - gone, used - row["size"]], self.retry[0]
        fresh = bool(self._last_error) or not self._last_sent
        self._last_error, self._last_sent = "", serialize.now_iso()
        if fresh:
            self._tell()

    def _tell(self) -> None:
        self.ctx.events.publish("admin.syslog", self.status())

    def status(self) -> dict:
        count, size = self.queued()
        return {"waiting": count, "waiting_bytes": size, "error": self._last_error, "last_sent": self._last_sent,
                "connected": self._writer is not None}

    async def test(self, cfg: dict) -> dict:
        """Send one event over a connection of its own, and say in plain words how it went."""
        event = {"uid": secrets.token_hex(8), "at": serialize.now_iso(), "kind": "test", "category": "admin", "status": "", "detail": {}}
        began = time.monotonic()
        try:
            reader, writer = await self._connect(cfg)
            try:
                version = writer.get_extra_info("ssl_object").version()
                writer.write(frame(message(event, self.hostname, False)))
                await asyncio.wait_for(writer.drain(), CONNECT_SECONDS)
                # With TLS 1.3 a collector refuses a missing or wrong client certificate only after the handshake.
                try:
                    data = await asyncio.wait_for(reader.read(1), min(2.0, self.settle))
                    if data == b"":
                        raise ConnectionResetError
                except asyncio.TimeoutError:
                    pass
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), 2)
        except Exception as exc:
            text = explain(exc, cfg)
            if isinstance(exc, ConnectionError) and not isinstance(exc, ConnectionRefusedError):
                text = ("The collector closed the connection at once." + (" It may not accept the client certificate." if cfg["cert"] else
                                                                          " It may want a client certificate."))
            return {"ok": False, "text": text}
        return {"ok": True, "ms": int((time.monotonic() - began) * 1000), "tls": version, "text": (
            "The test event was sent over an encrypted connection (%s)%s. Syslog has no receipt, so look for \"Test event from "
            "Cybertron\" in the collector." % ((version or "TLS").replace("TLSv", "TLS "), "" if cfg["verify"] else
                                               ", but nobody checked whose connection it is"))}

    # -- routes ----------------------------------------------------------------------------------
    def routes(self, router: Any) -> None:
        router.add_get("/api/admin/syslog", self.get_syslog)
        router.add_put("/api/admin/syslog", self._put_settings)
        router.add_post("/api/admin/syslog/test", self._test)
        router.add_post("/api/admin/syslog/clear", self._clear)

    def public(self) -> dict:
        cfg = self.config()
        return {**{k: cfg[k] for k in ("on", "host", "port", "verify", "contents", "categories", "max_mb", "ca", "cert")},
                "has_key": bool(cfg["key"]), "limits": LIMITS, "version": __version__, "status": self.status()}

    def _changed_config(self, body: dict) -> dict:
        old = self.config()
        new = dict(old)
        new["host"] = as_str(body, "host", max_len=253, default=old["host"]).strip("[]")
        if new["host"] and not _HOST_RE.fullmatch(new["host"]):
            raise ApiError(400, "Enter the name or the address of the collector, without anything around it.")
        for key, bounds in LIMITS.items():
            new[key] = as_int(body, key, old[key], *bounds)
        for key in ("on", "verify", "contents"):
            new[key] = as_bool(body, key, old[key])
        if "categories" in body:
            wanted = body["categories"]
            if not isinstance(wanted, list) or any(c not in CATEGORIES for c in wanted):
                raise ApiError(400, "categories can hold security, admin and runs")
            new["categories"] = [c for c in CATEGORIES if c in wanted]
        for key in ("ca", "cert", "key"):       # absent: unchanged; "": removed
            if body.get(key) is not None:
                new[key] = as_str(body, key, max_len=MAX_PEM)
        if new["cert"] and not new["key"]:
            raise ApiError(400, "A client certificate needs its private key.")
        if new["key"] and not new["cert"]:
            if body.get("key"):
                raise ApiError(400, "A private key needs its client certificate.")
            new["key"] = ""
        if new["on"] and not new["host"]:
            raise ApiError(400, "Enter the collector's name or address first.")
        try:
            make_context(new)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        return new

    async def get_syslog(self, request: Any) -> Any:
        return json_response(self.public())

    async def _put_settings(self, request: Any) -> Any:
        new = self._changed_config(await read_json(request))
        old = self.config()
        entry = {k: new[k] for k in ("on", "host", "port", "verify", "contents", "categories", "max_mb")}
        entry["client_certificate"] = bool(new["cert"])
        if old["on"] and not new["on"]:
            self.admin.log("user", "syslog.settings", entry)        # so that the collector hears of it, if it is there
        self.db.set_setting(SETTING, json.dumps(new))
        self._cfg = None
        if not new["contents"] or any(new[key] != old[key] for key in ("host", "port", "ca", "verify")):
            # What was agreed to was this collector, for as long as the switch is on. It holds for what still waits, too.
            self.db.x("UPDATE admin_syslog_queue SET size=size-length(more), more=NULL WHERE more IS NOT NULL")
            self._totals = None
        if new["on"] or not old["on"]:
            self.admin.log("user", "syslog.settings", entry)
        self._last_error = ""
        self._changed.set()
        self._wake.set()
        return json_response(self.public())

    async def _test(self, request: Any) -> Any:
        """With what the page shows, also before it is saved."""
        cfg = self._changed_config({**await read_json(request, allow_empty=True), "on": False})
        if not cfg["host"]:
            raise ApiError(400, "Enter the collector's name or address first.")
        result = await self.test(cfg)
        self.admin.log("user", "syslog.test", {"host": cfg["host"], "port": cfg["port"], "ok": result["ok"]})
        return json_response(result)

    async def _clear(self, request: Any) -> Any:
        await read_json(request, allow_empty=True)
        gone = self.db.x("DELETE FROM admin_syslog_queue")
        self._totals, self._dropped = None, 0
        self._save_dropped()
        self.admin.log("user", "syslog.queue_cleared", {"count": gone})
        return json_response({"ok": True, "removed": gone})
