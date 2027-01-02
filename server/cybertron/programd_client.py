"""Client for the per-program tool daemon ``programd`` (SPEC section 3), over its unix socket.

    await programd.call_tool(slug, call_id, name, args, timeout) -> {"ok","text","images","meta"}
    await programd.cancel(slug, call_id)
    await programd.health(slug)                -> {"ok": bool, ...}        (never raises)
    await programd.screenshot(slug, max_width) -> image bytes              (raises ProgramdError)
    await programd.list_files(slug, path)      -> {"path","entries":[...]} (raises ProgramdError)
    async with programd.open_file(slug, path) as f:  f.name, f.size, f.content_type, f.chunks()
    await programd.write_file(slug, path, data) -> dict                    (data: bytes or async iterable)

``call_tool`` never raises for transport problems: it returns ``ok: false`` with the reason in
``text`` so the agent loop can show it to the model. With ``CYBERTRON_FAKE=1`` an in-process fake
answers instead (canned tool results, a generated PNG screenshot, an in-memory file tree).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import posixpath
import shutil
import struct
import tempfile
import time
import zlib
from typing import Any, AsyncIterable, AsyncIterator

import aiohttp

from cybertron_common import images as _images

from .gridctl import fake_mode
from .peercred import PeerCredError, PeerVerifier

log = logging.getLogger("cybertron.programd")

try:
    from cybertron_common import paths as _paths

    def _socket_path(slug: str) -> str:
        return str(_paths.programd_socket(slug))
except Exception:  # pragma: no cover
    def _socket_path(slug: str) -> str:
        return f"/run/cybertron/{slug}/programd.sock"

DEFAULT_TOOL_TIMEOUT = 180.0
_CHUNK = 64 * 1024


class ProgramdError(Exception):
    """programd answered with an error or could not be reached. ``status`` is an HTTP-like code
    (503 = unreachable)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class FileStream:
    def __init__(self, name: str, size: int | None, content_type: str, iterator: AsyncIterator[bytes]):
        self.name = name
        self.size = size
        self.content_type = content_type
        self._iterator = iterator

    def chunks(self) -> AsyncIterator[bytes]:
        return self._iterator


def tool_error(text: str, **meta: Any) -> dict:
    return {"ok": False, "text": text, "images": [], "meta": meta}


# -- limits on what a program's socket may send us ------------------------------------------------
# programd runs as the program user in a directory the program owns, so a compromised program can serve these
# replies itself. Everything read from the socket is size-capped and re-validated here; programd's
# own limits (16 000 chars of text, one screenshot) are not trusted.
CAP_SMALL = 64 * 1024               # health, cancel, upload reply, error bodies
CAP_LISTING = 8 * 1024 * 1024       # /v1/files JSON
CAP_SCREENSHOT = 8 * 1024 * 1024    # /v1/screenshot image bytes
CAP_TOOL = 16 * 1024 * 1024         # /v1/tool JSON (text + one base64 screenshot or image_view picture)
CAP_MCP = 17 * 1024 * 1024          # /v1/mcp/request JSON (programd caps one message at 8 MiB)
MAX_MCP_MESSAGES = 256
TEXT_CAP = 20000                    # chars of tool text kept (programd cuts at 16 000 and marks it)
MAX_IMAGES = 2
MAX_IMAGE_B64 = 14 * 1024 * 1024    # a 10 MiB picture (the image_view limit) is 13.4 MiB of base64
MAX_META_JSON = 16 * 1024
MAX_LIST_ENTRIES = 5000
MAX_NAME = 1024
_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


def _clip_text(text: str, cap: int = TEXT_CAP) -> str:
    if len(text) <= cap:
        return text
    head = int(cap * 0.62)
    tail = max(0, cap - head - 100)
    cut = len(text) - head - tail
    return text[:head] + f"\n[... {cut} characters cut by the control server ...]\n" + (text[-tail:] if tail else "")


def _sniff_b64_image(b64: str) -> str:
    """Mime type of a base64 image judged by its first bytes ('' if it is not an image)."""
    try:
        head = base64.b64decode(b64[:64], validate=False)
    except (ValueError, TypeError):
        return ""
    mime = image_mime(head)
    return mime if mime in _IMAGE_MIMES else ""


def _clean_images(images: Any) -> list[dict]:
    out: list[dict] = []
    for item in images if isinstance(images, list) else []:
        if len(out) >= MAX_IMAGES:
            break
        b64 = item.get("b64") if isinstance(item, dict) else None
        if not isinstance(b64, str) or not b64 or len(b64) > MAX_IMAGE_B64:
            continue
        mime = _sniff_b64_image(b64)      # the declared mime is the peer's claim; use the bytes
        if mime:
            out.append({"mime": mime, "b64": b64})
    return out


def _clean_meta(meta: Any) -> dict:
    if not isinstance(meta, dict):
        return {}
    try:
        if len(json.dumps(meta, default=str)) > MAX_META_JSON:
            return {}
    except (TypeError, ValueError, RecursionError):
        return {}
    return meta


def _normalize_result(data: Any) -> dict:
    """A tool result as the runtime may rely on it: bounded text, at most MAX_IMAGES real
    images of bounded size, small meta."""
    if not isinstance(data, dict):
        return tool_error("programd returned a malformed tool result")
    text = data.get("text")
    if not isinstance(text, str):
        text = str(text or "")[: TEXT_CAP * 2]
    return {
        "ok": data.get("ok") is True,
        "text": _clip_text(text),
        "images": _clean_images(data.get("images")),
        "meta": _clean_meta(data.get("meta")),
    }


MAX_CODE_CHANGES = 100              # files in one answer of /v1/code (programd sends no more)
MAX_CODE_TEXT = 300 * 1024          # chars of one file in it


def _whole_text(value: Any) -> Any:
    """Without halves of a surrogate pair, which is how a file name that is not UTF-8 arrives: no such text can be
    stored."""
    return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace") if isinstance(value, str) and not value.isascii() else value


def _normalize_code(data: Any) -> dict:
    """An answer of /v1/code: a tool result plus what it did to text files, rebuilt field by field."""
    out = _normalize_result(data)
    del out["images"]
    out["text"] = _whole_text(out["text"])
    out["meta"] = {key: _whole_text(value) for key, value in out["meta"].items()}
    out["changes"] = []
    raw = data.get("changes") if isinstance(data, dict) else None
    for item in (raw if isinstance(raw, list) else [])[:MAX_CODE_CHANGES]:
        path = item.get("path") if isinstance(item, dict) else None
        if (not isinstance(path, str) or not path or len(path) > 4096 or path.startswith("/") or "\x00" in path
                or ".." in path.split("/")):
            continue
        texts = [item.get(key) for key in ("before", "after")]
        whole = all(t is None or (isinstance(t, str) and len(t) <= MAX_CODE_TEXT) for t in texts)
        texts = [_whole_text(t) if whole else None for t in texts]
        out["changes"].append({"path": _whole_text(path), "before": texts[0], "after": texts[1],
                               "existed": item.get("existed") is True, "exists": item.get("exists") is True})
    return out


def _short_str(value: Any, limit: int) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return str(value)[:limit]


def _number(value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return 0
    return value if -1e15 < value < 1e15 else 0


def _normalize_health(data: Any, slug: str) -> dict:
    """Only the documented scalar fields; a daemon that names another program is not this program's."""
    if not isinstance(data, dict):
        return {"ok": False, "error": "malformed health reply"}
    out = {
        "ok": data.get("ok", True) is True,
        "slug": _short_str(data.get("slug"), 64),
        "display": _short_str(data.get("display"), 16),
        "browser": _short_str(data.get("browser"), 16),
    }
    sandbox = data.get("browser_sandbox")
    if sandbox in ("on", "off", "unknown"):
        out["browser_sandbox"] = sandbox
    if isinstance(data.get("browser_error"), str) and data["browser_error"]:
        out["browser_error"] = " ".join(data["browser_error"].split())[:400]
    if out["slug"] != slug:
        return {"ok": False, "error": "the tool daemon on this socket belongs to another program",
                "slug": out["slug"]}
    if not out["ok"] and isinstance(data.get("error"), str):
        out["error"] = data["error"][:300]
    return out


def _normalize_listing(data: Any) -> dict:
    """Rebuild ``{"path","home","entries":[{"name","type","size","mtime"}]}`` field by field so
    nothing the program invented is forwarded to the browser."""
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ProgramdError(502, "programd returned a malformed listing")
    entries = []
    raw = data["entries"]
    for item in raw[:MAX_LIST_ENTRIES]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name or len(name) > MAX_NAME or "/" in name or "\x00" in name:
            continue
        is_dir = item.get("type") == "dir"
        entries.append({
            "name": name,
            "type": "dir" if is_dir else "file",
            "size": 0 if is_dir else max(0, int(_number(item.get("size")))),
            "mtime": _number(item.get("mtime")),
        })
    out = {"path": _short_str(data.get("path"), 4096 + 64), "entries": entries}
    if isinstance(data.get("home"), str):
        out["home"] = data["home"][:4096]
    if len(raw) > MAX_LIST_ENTRIES:
        out["truncated"] = True
    return out


def _normalize_mcp(data: Any) -> dict:
    """A /v1/mcp/request reply rebuilt from the documented fields. The JSON-RPC messages inside
    are the MCP server's (third-party) data; only their container shape is checked here."""
    if not isinstance(data, dict):
        raise ProgramdError(502, "programd returned a malformed MCP reply")
    messages = data.get("messages")
    out: dict = {
        "ok": data.get("ok") is True,
        "response": data.get("response") if isinstance(data.get("response"), dict) else None,
        "messages": [m for m in (messages if isinstance(messages, list) else [])[:MAX_MCP_MESSAGES]
                     if isinstance(m, dict)],
        "timeout": data.get("timeout") is True,
        "dead": data.get("dead") is True,
        "delivered": data.get("delivered") is True,
    }
    if out["dead"] or not out["ok"]:
        out["dead"] = True
        out["error"] = _short_str(data.get("error"), 500)
        out["stderr"] = _short_str(data.get("stderr"), 4000)
    return out


# =============================================================================================
# real backend
# =============================================================================================
_UNREACHABLE = (aiohttp.ClientConnectionError, FileNotFoundError, ConnectionError, PermissionError, OSError)


class _VerifiedUnixConnector(aiohttp.UnixConnector):
    """UnixConnector that authenticates the listener by uid on every new connection (see
    peercred.py). The verdict is taken on the connected socket, never on the path."""

    def __init__(self, path: str, slug: str, verifier: PeerVerifier, **kw: Any):
        super().__init__(path=path, **kw)
        self._cyb_slug = slug
        self._cyb_verifier = verifier

    async def _create_connection(self, req, traces, timeout):
        proto = await super()._create_connection(req, traces, timeout)
        try:
            transport = proto.transport
            self._cyb_verifier.check(
                transport.get_extra_info("socket") if transport is not None else None, self._cyb_slug, "programd"
            )
        except BaseException:
            proto.close()
            raise
        return proto


async def _read_capped(resp: aiohttp.ClientResponse, limit: int) -> bytes:
    """The response body, or ProgramdError(502) once it exceeds ``limit`` bytes. The connection is
    closed (not drained) on overflow."""
    declared = resp.content_length
    if declared is not None and declared > limit:
        resp.close()
        raise ProgramdError(502, "programd response too large")
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(_CHUNK):
        if len(buf) + len(chunk) > limit:
            resp.close()
            raise ProgramdError(502, "programd response too large")
        buf += chunk
    return bytes(buf)


class _RealBackend:
    def __init__(self, verifier: PeerVerifier | None = None, socket_path=None) -> None:
        self._sessions: dict[str, aiohttp.ClientSession] = {}
        self.verifier = verifier or PeerVerifier()
        self.socket_path = socket_path or _socket_path

    def _session(self, slug: str) -> aiohttp.ClientSession:
        session = self._sessions.get(slug)
        if session is None or session.closed:
            # force_close: programd restarts replace the socket; never reuse a stale connection.
            # It also means every request gets a fresh, freshly verified connection.
            connector = _VerifiedUnixConnector(self.socket_path(slug), slug, self.verifier, force_close=True)
            session = aiohttp.ClientSession(
                connector=connector, timeout=aiohttp.ClientTimeout(total=None, sock_connect=5),
                # Nothing a program answers may set cookies or be auto-decompressed without bound.
                cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
                headers={"X-Cybertron-Slug": slug, "Accept-Encoding": "identity"},
            )
            self._sessions[slug] = session
        return session

    async def _error(self, resp: aiohttp.ClientResponse) -> ProgramdError:
        message = ""
        with contextlib.suppress(Exception):
            body = (await _read_capped(resp, CAP_SMALL)).decode("utf-8", "replace")
            try:
                data = json.loads(body)
                message = str(data.get("error") or data.get("text") or "") if isinstance(data, dict) else ""
            except (ValueError, RecursionError):
                message = body.strip()
        status = resp.status if isinstance(resp.status, int) and 400 <= resp.status <= 599 else 502
        return ProgramdError(status, message[:300] or f"programd error {resp.status}")

    async def _json(self, slug: str, method: str, path: str, *, timeout: float,
                    max_bytes: int = CAP_SMALL, **kw) -> Any:
        try:
            async with self._session(slug).request(
                method, "http://programd" + path, timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=5),
                allow_redirects=False, **kw
            ) as resp:
                if resp.status != 200:
                    raise await self._error(resp)
                raw = await _read_capped(resp, max_bytes)
                try:
                    return json.loads(raw.decode("utf-8"))
                except (ValueError, RecursionError):
                    raise ProgramdError(502, "programd returned invalid JSON")
        except asyncio.TimeoutError:
            raise ProgramdError(504, "programd did not answer in time")
        except PeerCredError:
            raise ProgramdError(503, "the tool daemon socket is not served by this program's own user; refused")
        except _UNREACHABLE as exc:
            raise ProgramdError(503, f"programd is not reachable ({exc.__class__.__name__})")

    async def call_tool(self, slug, call_id, name, args, timeout) -> dict:
        data = await self._json(
            slug, "POST", "/v1/tool", timeout=timeout, max_bytes=CAP_TOOL,
            json={"call_id": call_id, "name": name, "args": args},
        )
        return _normalize_result(data)

    async def code(self, slug, call_id, op, args, timeout) -> dict:
        return _normalize_code(await self._json(slug, "POST", "/v1/code", timeout=timeout, max_bytes=CAP_TOOL,
                                                json={"call_id": call_id, "op": op, "args": args}))

    async def cancel(self, slug, call_id) -> dict:
        out = await self._json(slug, "POST", "/v1/cancel", timeout=10, json={"call_id": call_id})
        if not isinstance(out, dict):
            return {"ok": True, "cancelled": False}
        # "cancelled" is true only when programd actually stopped something (SPEC 3).
        return {"ok": bool(out.get("ok", True)), "cancelled": out.get("cancelled") is True}

    async def health(self, slug) -> dict:
        return _normalize_health(await self._json(slug, "GET", "/v1/health", timeout=4), slug)

    async def screenshot(self, slug, max_width, fmt) -> bytes:
        try:
            async with self._session(slug).get(
                "http://programd/v1/screenshot", params={"max_width": str(max_width), "format": fmt},
                timeout=aiohttp.ClientTimeout(total=15, sock_connect=5), allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise await self._error(resp)
                data = await _read_capped(resp, CAP_SCREENSHOT)
        except asyncio.TimeoutError:
            raise ProgramdError(504, "screenshot timed out")
        except PeerCredError:
            raise ProgramdError(503, "the tool daemon socket is not served by this program's own user; refused")
        except _UNREACHABLE as exc:
            raise ProgramdError(503, f"programd is not reachable ({exc.__class__.__name__})")
        if not data:
            raise ProgramdError(502, "programd returned an empty screenshot")
        return data

    async def list_files(self, slug, path) -> dict:
        data = await self._json(slug, "GET", "/v1/files", timeout=30, max_bytes=CAP_LISTING, params={"path": path})
        return _normalize_listing(data)

    async def resolve_paths(self, slug, paths) -> list[dict]:
        data = await self._json(slug, "POST", "/v1/paths", timeout=15, max_bytes=CAP_LISTING, json={"paths": paths})
        found = data.get("paths") if isinstance(data, dict) else None
        if not isinstance(found, list) or len(found) != len(paths):
            raise ProgramdError(502, "programd returned a malformed answer")
        out = []
        for item in found:
            if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].startswith("/") for k in ("location", "real")):
                raise ProgramdError(502, "programd returned a malformed answer")
            out.append({"location": posixpath.normpath(item["location"]), "real": posixpath.normpath(item["real"]), "exists": item.get("exists") is not False})
        return out

    @contextlib.asynccontextmanager
    async def open_file(self, slug, path):
        try:
            resp = await self._session(slug).get(
                "http://programd/v1/file", params={"path": path}, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=120),
            )
        except asyncio.TimeoutError:
            raise ProgramdError(504, "programd did not answer in time")
        except PeerCredError:
            raise ProgramdError(503, "the tool daemon socket is not served by this program's own user; refused")
        except _UNREACHABLE as exc:
            raise ProgramdError(503, f"programd is not reachable ({exc.__class__.__name__})")
        try:
            if resp.status != 200:
                raise await self._error(resp)
            # The file is streamed (never buffered). Its size and type are the peer's claims:
            # the type is not passed on, the size only when it is a plain identity-coded length.
            size = resp.content_length if not resp.headers.get("Content-Encoding") else None
            yield FileStream(
                posixpath.basename(path.rstrip("/")) or "file",
                size if size is not None and size >= 0 else None,
                "application/octet-stream",
                resp.content.iter_chunked(_CHUNK),
            )
        finally:
            resp.close()

    async def write_file(self, slug, path, data) -> dict:
        out = await self._json(
            slug, "PUT", "/v1/file", timeout=3600, params={"path": path}, data=data,
            headers={"Content-Type": "application/octet-stream"},
        )
        if not isinstance(out, dict):
            return {"ok": True}
        clean: dict = {"ok": bool(out.get("ok", True))}
        for key in ("path", "name"):
            if isinstance(out.get(key), str):
                clean[key] = out[key][:4096]
        if isinstance(out.get("size"), int) and not isinstance(out.get("size"), bool):
            clean["size"] = max(0, out["size"])
        return clean

    async def set_clipboard(self, slug, data, mime) -> dict:
        out = await self._json(slug, "POST", "/v1/clipboard", timeout=30, data=data,
                               headers={"Content-Type": mime})
        saved = out.get("saved_path") if isinstance(out, dict) else None
        return {"ok": True, "saved_path": saved[:4096] if isinstance(saved, str) and saved else None}

    # -- stdio MCP servers (programd /v1/mcp/*): programd shuttles JSON-RPC lines, see cybertron/mcp.py --
    async def mcp_start(self, slug, spec) -> dict:
        out = await self._json(slug, "POST", "/v1/mcp/start", timeout=30, json=spec)
        return {"ok": True, "started": isinstance(out, dict) and out.get("started") is True}

    async def mcp_request(self, slug, sid, send, wait_id, timeout) -> dict:
        out = await self._json(
            slug, "POST", "/v1/mcp/request", timeout=float(timeout) + 15, max_bytes=CAP_MCP,
            json={"id": sid, "send": send, "wait_id": wait_id, "timeout": timeout})
        return _normalize_mcp(out)

    async def mcp_stop(self, slug, sid=None) -> dict:
        out = await self._json(slug, "POST", "/v1/mcp/stop", timeout=20, json={"id": sid} if sid else {})
        stopped = out.get("stopped") if isinstance(out, dict) else 0
        return {"ok": True, "stopped": stopped if isinstance(stopped, int) and not isinstance(stopped, bool) else 0}

    async def mcp_status(self, slug) -> dict:
        out = await self._json(slug, "GET", "/v1/mcp/status", timeout=10, max_bytes=CAP_LISTING)
        servers = []
        for item in (out.get("servers") if isinstance(out, dict) and isinstance(out.get("servers"), list) else [])[:64]:
            if isinstance(item, dict):
                servers.append({"id": _short_str(item.get("id"), 64), "command": _short_str(item.get("command"), 500),
                                "alive": item.get("alive") is True, "pid": int(_number(item.get("pid"))),
                                "exit_code": item.get("exit_code") if isinstance(item.get("exit_code"), int) else None,
                                "error": _short_str(item.get("error"), 300),
                                "stderr": _short_str(item.get("stderr"), 4000)})
        return {"ok": True, "servers": servers}

    async def close(self) -> None:
        sessions, self._sessions = list(self._sessions.values()), {}
        for session in sessions:
            with contextlib.suppress(Exception):
                await session.close()

    async def forget(self, slug: str) -> None:
        session = self._sessions.pop(slug, None)
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()


# =============================================================================================
# fake backend
# =============================================================================================
def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def make_png(width: int, height: int, accent: tuple[int, int, int] = (0, 229, 255), tracer_y: int = -1) -> bytes:
    """A small Tron-style grid image (dark field, accent grid lines, one bright tracer row)."""
    width = max(8, min(int(width), 1920))
    height = max(8, min(int(height), 1200))
    bg = bytes((5, 7, 10))
    dim = bytes(max(0, c // 5) for c in accent)
    bright = bytes(accent)
    cell = max(8, width // 16)
    normal = bytearray()
    for x in range(width):
        normal += dim if x % cell == 0 else bg
    normal_row = b"\x00" + bytes(normal)
    line_row = b"\x00" + dim * width
    tracer_row = b"\x00" + bright * width
    rows = []
    for y in range(height):
        if y == tracer_y or y == height - 1 or y == 0:
            rows.append(tracer_row)
        elif y % cell == 0:
            rows.append(line_row)
        else:
            rows.append(normal_row)
    raw = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(raw, 6))
        + _png_chunk(b"IEND", b"")
    )


_ACCENTS = ((0, 229, 255), (255, 138, 0), (123, 227, 106), (255, 64, 200), (255, 220, 60), (255, 42, 77))


class FakeBackend:
    """Stands in for every program's programd. State is per slug and lives in memory."""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, tuple[bytes, float]]] = {}
        self.dirs: dict[str, set[str]] = {}
        self.links: dict[str, dict[str, str]] = dict()     # slug -> link -> target, for tests
        self.calls: list[tuple] = []          # (slug, name, args) for tests
        self.clipboard: dict[str, tuple[str, bytes]] = {}     # slug -> (mime, data) set last
        self.cancelled: list[tuple] = []      # (slug, call_id)
        self.down: set[str] = set()           # slugs whose programd should look unreachable
        self.tool_delay = 0.0
        self.desktop_up = None                # optional callable(slug) -> bool (wired to fake gridctl)
        # stdio MCP servers: a simulated grid runs nothing by default. With CYBERTRON_FAKE_MCP=1
        # (or mcp_local = True in tests) the configured commands run as the CURRENT user through
        # the real programd supervisor, so the feature can be tried on a dev machine.
        self.mcp_local = os.environ.get("CYBERTRON_FAKE_MCP", "") in ("1", "true", "yes")
        self.mcp_calls: list[tuple] = []      # (slug, op, id) for tests
        self._mcp: dict[str, Any] = {}        # slug -> cybertron_programd.mcp.McpSupervisor
        self._mcp_homes: list[str] = []

    # -- file tree ---------------------------------------------------------------------------
    def home(self, slug: str) -> str:
        return f"/home/program-{slug}"

    def _tree(self, slug: str):
        if slug not in self.files:
            home = self.home(slug)
            now = time.time()
            self.dirs[slug] = {"/", "/home", home, f"{home}/.cybertron", f"{home}/.cybertron/inbox",
                               f"{home}/Desktop", f"{home}/Documents", f"{home}/Downloads"}
            self.files[slug] = {
                f"{home}/README.txt": (b"This is a simulated home directory (CYBERTRON_FAKE=1).\n", now),
                f"{home}/.cybertron/terminal.log": (b"", now),
            }
        return self.files[slug], self.dirs[slug]

    def resolve(self, slug: str, path: str | None, default_dir: str | None = None) -> str:
        home = self.home(slug)
        path = (path or "").strip()
        if not path:
            return default_dir or home
        if path == "~":
            return home
        if path.startswith("~/"):
            path = home + path[1:]
        elif not path.startswith("/"):
            path = posixpath.join(default_dir or home, path)
        return posixpath.normpath(path)

    def _mkdirs(self, slug: str, path: str) -> None:
        _, dirs = self._tree(slug)
        while path and path not in dirs:
            dirs.add(path)
            path = posixpath.dirname(path)

    def put(self, slug: str, path: str, data: bytes) -> None:
        files, dirs = self._tree(slug)
        if path in dirs:
            raise ProgramdError(400, f"{path} is a directory")
        self._mkdirs(slug, posixpath.dirname(path))
        files[path] = (bytes(data), time.time())

    def listing(self, slug: str, path: str) -> dict:
        files, dirs = self._tree(slug)
        if path not in dirs:
            raise ProgramdError(404, f"no such directory: {path}")
        entries = []
        for d in dirs:
            if d != path and posixpath.dirname(d) == path:
                entries.append({"name": posixpath.basename(d), "type": "dir", "size": 0, "mtime": 0})
        for f, (data, mtime) in files.items():
            if posixpath.dirname(f) == path:
                entries.append({"name": posixpath.basename(f), "type": "file", "size": len(data), "mtime": mtime})
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        return {"path": path, "entries": entries}

    def _check_up(self, slug: str) -> None:
        if slug in self.down or (self.desktop_up is not None and not self.desktop_up(slug)):
            raise ProgramdError(503, "programd is not reachable (simulated desktop is stopped)")

    # -- programd API ------------------------------------------------------------------------------
    async def call_tool(self, slug, call_id, name, args, timeout) -> dict:
        self._check_up(slug)
        self.calls.append((slug, name, dict(args or {})))
        if self.tool_delay:
            await asyncio.sleep(self.tool_delay)
        args = args or {}
        try:
            return self._tool(slug, name, args)
        except ProgramdError as exc:
            return tool_error(exc.message)

    def _snapshot(self, url: str) -> str:
        return (
            f"url: {url}\ntitle: Simulated page\ntabs: [0*] Simulated page\n\n"
            '[1] link "Home"\n[2] textbox "Search"\n[3] button "Go"\n\n'
            "This is a simulated browser (CYBERTRON_FAKE=1). No real page was loaded."
        )

    def _tool(self, slug: str, name: str, args: dict) -> dict:
        files, dirs = self._tree(slug)
        ok = lambda text, images=None, **meta: {"ok": True, "text": text, "images": images or [], "meta": meta}
        if name == "shell_exec":
            command = str(args.get("command", ""))
            output = command[5:].strip().strip("'\"") if command.startswith("echo ") else "(simulated shell: no output)"
            log_path = f"{self.home(slug)}/.cybertron/terminal.log"
            old = files.get(log_path, (b"", 0))[0]
            files[log_path] = (old + f"$ {command}\n{output}\n".encode("utf-8"), time.time())
            return ok(f"exit code: 0\n{output}", exit_code=0)
        if name == "shell_background":
            return ok("started background job\njob_id: fake-1", job_id="fake-1")
        if name == "shell_job":
            return ok("(simulated job: no output)")
        if name == "file_write":
            path = self.resolve(slug, args.get("path"))
            content = str(args.get("content", ""))
            self.put(slug, path, content.encode("utf-8"))
            return ok(f"wrote {len(content)} characters to {path}")
        if name == "file_read":
            path = self.resolve(slug, args.get("path"))
            if path not in files:
                raise ProgramdError(404, f"no such file: {path}")
            lines = files[path][0].decode("utf-8", "replace").splitlines()
            return ok("\n".join(f"{i + 1:>6}\t{line}" for i, line in enumerate(lines)))
        if name == "file_edit":
            path = self.resolve(slug, args.get("path"))
            if path not in files:
                raise ProgramdError(404, f"no such file: {path}")
            text = files[path][0].decode("utf-8", "replace")
            old, new = str(args.get("old", "")), str(args.get("new", ""))
            count = text.count(old) if old else 0
            if count == 0:
                raise ProgramdError(400, "old text not found")
            if count > 1 and not args.get("replace_all"):
                raise ProgramdError(400, f"old text matches {count} times; pass replace_all")
            self.put(slug, path, text.replace(old, new).encode("utf-8"))
            return ok(f"replaced {count} occurrence(s) in {path}")
        if name == "file_list":
            listing = self.listing(slug, self.resolve(slug, args.get("path")))
            rows = [f"{'d' if e['type'] == 'dir' else '-'} {e['size']:>8} {e['name']}" for e in listing["entries"]]
            return ok(listing["path"] + "\n" + "\n".join(rows))
        if name == "image_view":
            path = self.resolve(slug, args.get("path"))
            if path not in files:
                raise ProgramdError(404, f"no such file: {path}")
            data = files[path][0]
            try:
                info = _images.inspect(data)
            except _images.ImageError as exc:
                return {"ok": False, "text": f"{path} cannot be viewed: {exc}.", "images": [], "meta": {}}
            return ok(f"{path}: {info.label} image, {info.width}x{info.height} px, {info.size} bytes.",
                      [{"mime": info.mime, "b64": base64.b64encode(data).decode("ascii")}],
                      mime=info.mime, width=info.width, height=info.height, bytes=info.size)
        if name == "desktop_screenshot":
            png = self._png(slug, 640)
            return ok(
                "Open windows:\n0x01000001  PROGRAM TERMINAL\n(simulated desktop)",
                [{"mime": "image/png", "b64": base64.b64encode(png).decode("ascii")}],
            )
        if name == "browser_navigate":
            return ok(self._snapshot(str(args.get("url", "about:blank"))))
        if name.startswith("browser_"):
            return ok(self._snapshot("about:blank"))
        if name.startswith("desktop_"):
            return ok(f"(simulated desktop) {name} done")
        return {"ok": False, "text": f"unknown tool: {name}", "images": [], "meta": {}}

    async def code(self, slug, call_id, op, args, timeout) -> dict:
        from .code_fake import run          # late: only a simulated grid needs it

        self._check_up(slug)
        self.calls.append((slug, "code." + op, dict(args or {})))
        if self.tool_delay:
            await asyncio.sleep(self.tool_delay)
        return _normalize_code(run(self, slug, op, args or {}))

    async def cancel(self, slug, call_id) -> dict:
        self.cancelled.append((slug, call_id))
        return {"ok": True, "cancelled": True}

    # -- stdio MCP servers ---------------------------------------------------------------------
    def _supervisor(self, slug: str, create: bool = True):
        self._check_up(slug)
        if not self.mcp_local:
            raise ProgramdError(501, "command (stdio) MCP servers do not run in simulation mode "
                                 "(start the server with CYBERTRON_FAKE_MCP=1 to run them as the current user)")
        sup = self._mcp.get(slug)
        if sup is None and create:
            try:
                from pathlib import Path

                from cybertron_programd.config import Config
                from cybertron_programd.mcp import McpSupervisor
            except Exception as exc:
                raise ProgramdError(501, f"the programd package is not importable here: {exc}")
            home = tempfile.mkdtemp(prefix=f"cybertron-fake-{slug}-")
            self._mcp_homes.append(home)
            cfg = Config(slug=slug, home=Path(os.path.realpath(home)), socket_path=Path(home) / "programd.sock",
                         display="", cdp_port=0, geometry="1440x900", env_file=Path(home) / "none.env")
            sup = self._mcp[slug] = McpSupervisor(cfg)
        return sup

    async def mcp_start(self, slug, spec) -> dict:
        from cybertron_programd.mcp import McpBadRequest, McpLimit
        self.mcp_calls.append((slug, "start", spec.get("id")))
        try:
            out = await self._supervisor(slug).start(dict(spec))
        except McpBadRequest as exc:
            raise ProgramdError(400, str(exc))
        except McpLimit as exc:
            raise ProgramdError(409, str(exc))
        return {"ok": True, "started": out.get("started") is True}

    async def mcp_request(self, slug, sid, send, wait_id, timeout) -> dict:
        from cybertron_programd.mcp import McpBadRequest, McpGone
        try:
            out = await self._supervisor(slug).request(
                {"id": sid, "send": send, "wait_id": wait_id, "timeout": timeout})
        except McpBadRequest as exc:
            raise ProgramdError(400, str(exc))
        except McpGone as exc:
            out = {"ok": False, "dead": True, "delivered": exc.delivered, "error": str(exc), "stderr": exc.stderr}
        return _normalize_mcp(json.loads(json.dumps(out)))

    async def mcp_stop(self, slug, sid=None) -> dict:
        self.mcp_calls.append((slug, "stop", sid))
        sup = self._mcp.get(slug)
        return {"ok": True, "stopped": await sup.stop(sid) if sup is not None else 0}

    async def mcp_status(self, slug) -> dict:
        sup = self._mcp.get(slug)
        return {"ok": True, "servers": sup.status()["servers"] if sup is not None else []}

    async def health(self, slug) -> dict:
        self._check_up(slug)
        return {"ok": True, "slug": slug, "display": ":0", "browser": "down", "browser_sandbox": "unknown"}

    def _png(self, slug: str, max_width: int) -> bytes:
        width = max(64, min(int(max_width or 640), 1440))
        height = width * 10 // 16
        accent = _ACCENTS[zlib.crc32(slug.encode("utf-8")) % len(_ACCENTS)]
        return make_png(width, height, accent, tracer_y=int(time.time() * 6) % height)

    async def screenshot(self, slug, max_width, fmt) -> bytes:
        self._check_up(slug)
        return self._png(slug, max_width)

    async def list_files(self, slug, path) -> dict:
        self._check_up(slug)
        return self.listing(slug, self.resolve(slug, path))

    async def resolve_paths(self, slug, paths) -> list[dict]:
        self._check_up(slug)
        files, dirs = self._tree(slug)
        out = []
        for path in paths:
            full = self.resolve(slug, path)
            links = self.links.get(slug, {})
            real = next((target + full[len(link):] for link, target in links.items() if full == link or full.startswith(link + "/")), full)
            parent = real if full not in links else full
            out.append({"location": parent, "real": real, "exists": full in files or full in dirs or full in links})
        return out

    @contextlib.asynccontextmanager
    async def open_file(self, slug, path):
        self._check_up(slug)
        files, _ = self._tree(slug)
        full = self.resolve(slug, path)
        if full not in files:
            raise ProgramdError(404, f"no such file: {full}")
        data = files[full][0]

        async def chunks():
            for i in range(0, len(data), _CHUNK):
                yield data[i:i + _CHUNK]

        yield FileStream(posixpath.basename(full), len(data), "application/octet-stream", chunks())

    async def write_file(self, slug, path, data) -> dict:
        self._check_up(slug)
        if isinstance(data, (bytes, bytearray)):
            body = bytes(data)
        else:
            buf = bytearray()
            async for chunk in data:
                buf += chunk
            body = bytes(buf)
        full = self.resolve(slug, path, default_dir=f"{self.home(slug)}/.cybertron/inbox")
        self.put(slug, full, body)
        return {"ok": True, "path": full, "size": len(body)}

    async def set_clipboard(self, slug, data, mime) -> dict:
        self._check_up(slug)
        self.clipboard[slug] = (mime, bytes(data))
        if not mime.startswith("image/"):
            return {"ok": True, "saved_path": None}
        name = "paste-%s-%s.%s" % (time.strftime("%Y%m%d-%H%M%S", time.gmtime()), os.urandom(3).hex(),
                                   _images.EXTENSIONS[mime])
        full = f"{self.home(slug)}/.cybertron/inbox/{name}"
        self.put(slug, full, data)
        return {"ok": True, "saved_path": full}

    async def close(self) -> None:
        sups, self._mcp = list(self._mcp.values()), {}
        for sup in sups:
            with contextlib.suppress(Exception):
                await sup.close()
        for home in self._mcp_homes:
            shutil.rmtree(home, ignore_errors=True)
        self._mcp_homes = []

    async def forget(self, slug: str) -> None:
        sup = self._mcp.pop(slug, None)
        if sup is not None:
            with contextlib.suppress(Exception):
                await sup.close()
        self.files.pop(slug, None)
        self.clipboard.pop(slug, None)
        self.dirs.pop(slug, None)
        self.down.discard(slug)


# =============================================================================================
# public client
# =============================================================================================
class ProgramdClient:
    def __init__(self, fake: bool | None = None, *, peer_uid=None, socket_path=None):
        """``peer_uid(slug) -> uid`` overrides how the uid that must own a program's programd is
        resolved (default: the Linux user ``program-<slug>``); ``socket_path(slug)`` overrides where
        the socket is. Both exist for tests."""
        self.fake = fake_mode() if fake is None else bool(fake)
        self.verifier = PeerVerifier(peer_uid, enabled=not self.fake)
        self.backend = FakeBackend() if self.fake else _RealBackend(self.verifier, socket_path)

    async def call_tool(self, slug: str, call_id: str, name: str, args: dict | None = None,
                        timeout: float | None = None) -> dict:
        timeout = float(timeout) if timeout else DEFAULT_TOOL_TIMEOUT
        try:
            return await asyncio.wait_for(
                self.backend.call_tool(slug, call_id, name, args or {}, timeout + 10), timeout
            )
        except asyncio.TimeoutError:
            stopped = False
            with contextlib.suppress(Exception):
                stopped = (await asyncio.wait_for(self.cancel_detail(slug, call_id), 5))["cancelled"]
            tail = (" and was cancelled." if stopped else
                    "; the tool daemon did not confirm that it was stopped, so it may still be running.")
            return tool_error(f"Tool {name} timed out after {int(timeout)} s{tail}", error="timeout",
                              cancelled=stopped)
        except ProgramdError as exc:
            if exc.status == 503:
                return tool_error(
                    "The program's desktop is not running or its tool daemon is not reachable. " + exc.message,
                    error="unreachable",
                )
            return tool_error(f"Tool daemon error: {exc.message}", error="programd", status=exc.status)

    async def code(self, slug: str, call_id: str, op: str, args: dict | None = None, timeout: float = 60) -> dict:
        """One step of the coding agent (programd's code.py): ``{"ok","text","meta","changes"}``. Like
        ``call_tool`` it never raises for a daemon that fails: the reason is in ``text``."""
        try:
            return await self.backend.code(slug, call_id, op, args or {}, timeout)
        except ProgramdError as exc:
            if exc.status == 504:
                await self.cancel(slug, call_id)
            text = {404: "The program's tool service is from an older version of Cybertron. Stop its desktop and start "
                         "it again, then retry.",
                    503: "The program's desktop is not running or its tool daemon is not reachable. " + exc.message,
                    504: "This took too long and was stopped."}.get(exc.status, f"Tool daemon error: {exc.message}")
            return {"ok": False, "text": text, "changes": [],
                    "meta": {"error": "unreachable" if exc.status in (404, 503) else "programd"}}

    async def cancel(self, slug: str, call_id: str) -> bool:
        """Ask programd to kill a running call. Returns False if it could not be told."""
        return (await self.cancel_detail(slug, call_id))["told"]

    async def cancel_detail(self, slug: str, call_id: str) -> dict:
        """``{"told": programd answered, "cancelled": programd actually stopped something}``. A call
        that had already finished, or a tool that cannot be interrupted (file tools), is
        told-but-not-cancelled."""
        try:
            out = await self.backend.cancel(slug, call_id)
        except (ProgramdError, asyncio.TimeoutError) as exc:
            log.info("cancel %s/%s failed: %s", slug, call_id, exc)
            return {"told": False, "cancelled": False}
        return {"told": True, "cancelled": isinstance(out, dict) and out.get("cancelled") is True}

    async def health(self, slug: str) -> dict:
        try:
            data = await self.backend.health(slug)
        except (ProgramdError, asyncio.TimeoutError) as exc:
            return {"ok": False, "error": str(exc)}
        if not isinstance(data, dict):
            return {"ok": False, "error": "malformed health reply"}
        data.setdefault("ok", True)
        if data.get("ok") and data.get("slug") != slug:
            # Defence in depth behind the peer-uid check: this daemon serves another program.
            log.error("SECURITY: programd on the socket of %s reports slug %r", slug, data.get("slug"))
            return {"ok": False, "error": "the tool daemon on this socket belongs to another program"}
        return data

    async def screenshot(self, slug: str, max_width: int = 640, format: str = "jpeg") -> bytes:
        return await self.backend.screenshot(slug, int(max_width), format)

    async def list_files(self, slug: str, path: str = "") -> dict:
        return await self.backend.list_files(slug, path)

    async def resolve_paths(self, slug: str, paths: list[str]) -> list[dict]:
        """``[{"location", "real", "exists"}]``, absolute: the entry itself, and where it leads to when links are
        followed. Relative paths count from where the program's shell is. Raises ProgramdError. Like everything from
        programd this is what the program's own user says."""
        return await self.backend.resolve_paths(slug, paths)

    def open_file(self, slug: str, path: str):
        return self.backend.open_file(slug, path)

    async def write_file(self, slug: str, path: str, data: bytes | AsyncIterable[bytes]) -> dict:
        return await self.backend.write_file(slug, path, data)

    async def set_clipboard(self, slug: str, data: bytes, mime: str) -> dict:
        """Put ``data`` (``text/plain`` as UTF-8, or an image) on the desktop's clipboard.
        ``saved_path``: where an image was also saved (None for text, or if that failed)."""
        return await self.backend.set_clipboard(slug, data, mime)

    # -- stdio MCP servers. These raise ProgramdError; cybertron/mcp.py turns it into an MCP error. --
    async def mcp_start(self, slug: str, spec: dict) -> dict:
        """Start (or keep) the server ``spec["id"]``: ``{"id","command","args","env","cwd"}``."""
        return await self.backend.mcp_start(slug, spec)

    async def mcp_request(self, slug: str, sid: str, send: list, wait_id: Any, timeout: float) -> dict:
        """Write ``send`` to the server and wait for the response to ``wait_id`` (None: do not
        wait). ``{"ok","response","messages","timeout","dead","delivered"[,"error","stderr"]}``."""
        return await self.backend.mcp_request(slug, sid, send, wait_id, timeout)

    async def mcp_stop(self, slug: str, sid: str | None = None) -> dict:
        """Stop one server, or every MCP server of the program (``sid`` None)."""
        return await self.backend.mcp_stop(slug, sid)

    async def mcp_status(self, slug: str) -> dict:
        return await self.backend.mcp_status(slug)

    async def forget(self, slug: str) -> None:
        """Drop per-program state (connections) after a program is deleted."""
        await self.backend.forget(slug)

    async def close(self) -> None:
        await self.backend.close()


def image_mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "application/octet-stream"
