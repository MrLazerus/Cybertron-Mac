"""MCP (Model Context Protocol) client: resources of kind ``mcp`` become tools for the model.

Implements protocol revision 2025-11-25 by hand (stdlib + aiohttp), accepting servers that
answer with 2025-06-18, 2025-03-26 or 2024-11-05:

* JSON-RPC 2.0; ``initialize`` → ``notifications/initialized``; ``tools/list`` with cursor
  pagination; ``tools/call``. Server→client ``ping`` is answered, every other server→client
  request is refused with "method not found" (no sampling, roots or elicitation), notifications
  are ignored except ``notifications/tools/list_changed`` (the tool cache is invalidated).
* Two transports behind one interface (``Transport``):
  - ``HttpTransport`` — Streamable HTTP, spoken from this process so the secret headers never
    reach a program. Replies may be plain JSON or an SSE stream; the session id and the protocol
    version are echoed; a stale session (404) is re-initialised; a stream cut before the answer
    is resumed with ``Last-Event-ID``. The deprecated HTTP+SSE transport is not implemented.
  - ``StdioTransport`` — the server process runs as the program's Linux user under that program's programd,
    which only shuttles JSON-RPC lines (programd ``/v1/mcp/*``).
* ``McpManager`` (``ctx.mcp``) owns one session per (program, resource), the tool cache (stored in
  ``resources.mcp_state``: one per HTTP resource, one per (program, resource) for a command server,
  because each program runs its own instance as its own user) and the mapping between MCP tools and
  the function names the model sees (``mcp__<server>__<tool>``).

Everything a server sends is untrusted third-party data: sizes are capped, tool definitions are
validated before they reach a provider, and secrets configured for a server are scrubbed from
errors and results.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import urljoin, urlsplit

import aiohttp

from . import __version__, audience, serialize, vault
from .api_util import maintenance
from .programd_client import ProgramdError

log = logging.getLogger("cybertron.mcp")

PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
CLIENT_INFO = {"name": "cybertron", "title": "Cybertron", "version": __version__}

MAX_MESSAGE_BYTES = 8 * 1024 * 1024         # one JSON-RPC message (HTTP body, SSE event)
MAX_STREAM_BYTES = 32 * 1024 * 1024         # one SSE stream, all events together
MAX_ERROR_BYTES = 64 * 1024
MAX_REDIRECTS = 3
MAX_PAGES = 50
MAX_LISTED_TOOLS = 2000

MAX_TOOLS_PER_SERVER = 64
MAX_TOOLS_PER_PROGRAM = 128
MAX_SCHEMA_BYTES = 16 * 1024
MAX_DESCRIPTION = 1024
MAX_TOOL_NAME = 128                         # what the protocol allows a server to use
RESULT_CAP = 20000                          # chars of a tool result; same cap as programd tool text
CACHE_TTL_S = 600.0
DISCOVERY_TIMEOUT_S = 10.0
RETRY_MIN_S, RETRY_MAX_S = 60.0, 300.0      # pause between discovery attempts on a failing server
DEFAULT_TIMEOUT_S = 60
MIN_TIMEOUT_S, MAX_TIMEOUT_S = 5, 600

TOOL_PREFIX = "mcp__"
TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
SLUG_MAX = 24
PERMISSIVE_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": True}
# Root-level keywords providers refuse in function parameters (the whole request fails).
SCHEMA_ROOT_REFUSED = ("anyOf", "oneOf", "allOf", "not", "enum", "$ref")
CONNECTION_KEYS = ("transport", "url", "headers", "verify_tls", "command", "args", "env", "cwd")

Handler = Callable[[dict], Awaitable["dict | None"]]


class McpError(Exception):
    """Talking to an MCP server failed. ``kind``: protocol | transport | timeout | rpc."""

    def __init__(self, message: str, *, kind: str = "protocol", code: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.code = code


class SessionLost(McpError):
    """The session is gone and the message was NOT processed (stale HTTP session, a stdio
    process that was not running): initialising again and repeating the request is safe."""

    def __init__(self, message: str):
        super().__init__(message, kind="transport")


# =============================================================================================
# configuration helpers
# =============================================================================================
def is_mcp_tool(name: Any) -> bool:
    return isinstance(name, str) and name.startswith(TOOL_PREFIX)


def load_config(row: dict) -> dict:
    """The stored configuration of an mcp resource, with defaults filled in."""
    cfg = serialize.loads(row.get("mcp"), {})
    cfg.setdefault("transport", "http")
    cfg.setdefault("enabled", True)
    cfg.setdefault("timeout_seconds", DEFAULT_TIMEOUT_S)
    cfg.setdefault("disabled_tools", [])
    return cfg


def load_state(row: dict, program_id: int | None = None) -> dict:
    """Connection state of an mcp resource as it applies to ``program_id`` (a command server has
    one state per program; see ``serialize.mcp_state_of``)."""
    state, _ = serialize.mcp_state_of(row, program_id)
    if not isinstance(state.get("tools"), list):
        state["tools"] = []
    return state


def fingerprint(cfg: dict, slug: str = "") -> str:
    """Identity of "this server as it is reached now". A session is rebuilt when it changes."""
    part = {key: cfg.get(key) for key in CONNECTION_KEYS}
    return hashlib.sha256(json.dumps([slug, part], sort_keys=True, default=str).encode("utf-8")).hexdigest()


def origin_of(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    return scheme, (parts.hostname or "").lower(), port or (443 if scheme == "https" else 80)


def secret_values(cfg: dict) -> list[str]:
    values = list((cfg.get("headers") or {}).values()) + list((cfg.get("env") or {}).values())
    return [v for v in values if isinstance(v, str) and len(v) >= 6]


def scrub(text: str, secrets: list[str]) -> str:
    for value in secrets:
        if value in text:
            text = text.replace(value, "***")
        # "Bearer <token>": the token alone must not survive either
        _, _, tail = value.partition(" ")
        if len(tail) >= 6 and tail in text:
            text = text.replace(tail, "***")
    return text


def clip(text: str, cap: int = RESULT_CAP) -> str:
    if len(text) <= cap:
        return text
    head = int(cap * 0.62)
    tail = max(0, cap - head - 100)
    cut = len(text) - head - tail
    return text[:head] + "\n[... %d characters cut by the control server ...]\n" % cut + (text[-tail:] if tail else "")


def _one_line(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


# =============================================================================================
# tool definitions: validation and naming
# =============================================================================================
def clean_schema(schema: Any) -> tuple[dict, str]:
    """A server's ``inputSchema`` as it may be handed to a provider, plus a note when it had to
    be replaced by a permissive object schema."""
    if not isinstance(schema, dict):
        return dict(PERMISSIVE_SCHEMA), "no input schema; any arguments are accepted"
    kind = schema.get("type", "object")
    if kind != "object":
        return dict(PERMISSIVE_SCHEMA), "input schema is not an object schema; any arguments are accepted"
    try:
        size = len(json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError, RecursionError):
        return dict(PERMISSIVE_SCHEMA), "input schema is not valid JSON; any arguments are accepted"
    if size > MAX_SCHEMA_BYTES:
        return dict(PERMISSIVE_SCHEMA), ("input schema is larger than %d KB; any arguments are accepted"
                                         % (MAX_SCHEMA_BYTES // 1024))
    refused = [key for key in SCHEMA_ROOT_REFUSED if key in schema]
    if refused:
        return dict(PERMISSIVE_SCHEMA), ("input schema uses %s at the top level, which model providers refuse; "
                                         "any arguments are accepted" % "/".join(refused))
    properties = schema.get("properties")
    if properties is not None and (not isinstance(properties, dict)
                                   or any(not isinstance(k, str) or not isinstance(v, dict)
                                          for k, v in properties.items())):
        return dict(PERMISSIVE_SCHEMA), "input schema has malformed properties; any arguments are accepted"
    out = {key: value for key, value in schema.items() if key not in ("$schema", "$id")}
    out["type"] = "object"
    out["properties"] = dict(properties or {})
    required = out.pop("required", None)
    if isinstance(required, list):
        names = [n for n in dict.fromkeys(n for n in required if isinstance(n, str)) if n in out["properties"]]
        if names:
            out["required"] = names
    return out, ""


def sanitize_tools(raw: Any) -> tuple[list[dict], int]:
    """Server-provided tool list → what is cached: ``[{"name","description","input_schema"[,"note"]}]``
    (at most MAX_TOOLS_PER_SERVER) and how many valid tools were dropped by that cap."""
    tools: list[dict] = []
    seen: set[str] = set()
    dropped = 0
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name or len(name) > MAX_TOOL_NAME or name in seen \
                or any(ord(c) < 32 for c in name):
            continue
        seen.add(name)
        if len(tools) >= MAX_TOOLS_PER_SERVER:
            dropped += 1
            continue
        description = item.get("description")
        if not isinstance(description, str) or not description.strip():
            description = item.get("title") if isinstance(item.get("title"), str) else ""
        schema, note = clean_schema(item.get("inputSchema"))
        entry = {"name": name, "description": description.strip()[:MAX_DESCRIPTION], "input_schema": schema}
        if note:
            entry["note"] = note
        tools.append(entry)
    return tools, dropped


# -- pinned tool definitions (trust on first use) ------------------------------------------------
# A server could change what a tool says it does after the user looked at it and granted ALWAYS
# ALLOW (a new description is a new instruction to the model). The first listing of a server is
# adopted as it is; from then on a tool whose definition differs is "changed": it is left out of
# every run, a call to it fails, its ALWAYS ALLOW grants are dropped, and it stays so until the
# user accepts the new definition under Resources. A tool name the server did not list before is
# held back the same way (otherwise renaming a tool would get around the check). Pins survive a
# change to the connection settings (``carry_pins``): a new address or a new token is no reason
# to trust whatever the server says next.
MAX_PINS = 256


def tool_digest(item: Any) -> str:
    """sha256 of the canonical JSON of a tool definition as the server sent it:
    ``{"name", "title", "description", "inputSchema"}`` (missing fields are null). ``title``
    counts because it is what the model is told when ``description`` is empty."""
    item = item if isinstance(item, dict) else {}
    part = {"name": item.get("name"), "title": item.get("title"), "description": item.get("description"),
            "inputSchema": item.get("inputSchema")}
    try:
        text = json.dumps(part, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    except (TypeError, ValueError, RecursionError):
        text = json.dumps({"name": str(item.get("name")), "unserialisable": True})
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def raw_digests(raw: Any, names: Iterable[str]) -> dict[str, str]:
    """``{tool name: digest}`` for the listed tools that made it into the cache."""
    wanted = set(names)
    out: dict[str, str] = {}
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and item.get("name") in wanted and item["name"] not in out:
            out[item["name"]] = tool_digest(item)
    return out


def compare_pins(pins: Any, changed: Any, digests: dict[str, str]) -> tuple[dict, dict, list[str]]:
    """New ``(pins, changed, newly changed names)`` after a listing. ``pins`` None (never
    pinned): everything is adopted silently. Otherwise a tool whose digest differs from its pin,
    or that has no pin (a new name), is "changed" until accepted. Pure function."""
    if not isinstance(pins, dict):
        return dict(digests), {}, []
    pins = {str(k): v for k, v in pins.items() if isinstance(v, str)}
    old_changed = {str(k): v for k, v in (changed if isinstance(changed, dict) else {}).items() if isinstance(v, str)}
    new_changed: dict[str, str] = {}
    newly: list[str] = []
    for name, digest in digests.items():
        if pins.get(name) != digest:            # changed, or a name not seen before
            new_changed[name] = digest
            if old_changed.get(name) != digest:
                newly.append(name)
    if len(pins) > MAX_PINS:                    # forget tools that are gone first
        pins = {k: v for k, v in pins.items() if k in digests} | dict(
            list((k, v) for k, v in pins.items() if k not in digests)[:max(0, MAX_PINS - len(digests))])
    return pins, new_changed, newly


def carry_pins(old_state: Any, old_cfg: dict, new_cfg: dict) -> str | None:
    """The ``mcp_state`` to store when the connection settings of a server change: the cached
    tools go, the pins stay. Same transport: each state keeps its own pins (a command server has
    one per program). Otherwise the pins all states agree on become the seed every instance
    starts from. None when nothing was ever pinned."""
    raw = serialize.loads(old_state, {}) if isinstance(old_state, (str, bytes)) or old_state is None else old_state
    if not isinstance(raw, dict):
        return None
    old_stdio = (old_cfg or {}).get("transport") == "stdio"
    new_stdio = (new_cfg or {}).get("transport") == "stdio"
    per = raw.get("programs") if old_stdio and isinstance(raw.get("programs"), dict) else {}
    found = [raw.get("pins")] + [s.get("pins") for s in per.values() if isinstance(s, dict)]
    found = [p for p in found if isinstance(p, dict)]
    if not found:
        return None
    merged: dict[str, str] = {}
    conflict: set[str] = set()
    for pins in found:
        for name, digest in pins.items():
            if not isinstance(digest, str):
                continue
            if merged.setdefault(str(name), digest) != digest:
                conflict.add(str(name))
    merged = {k: v for k, v in merged.items() if k not in conflict}
    out: dict[str, Any] = {"pins": merged}
    if old_stdio and new_stdio:
        out["programs"] = {str(k): {"pins": s["pins"]} for k, s in per.items()
                       if isinstance(s, dict) and isinstance(s.get("pins"), dict)}
    return serialize.dumps(out)


def changed_names(state: dict) -> set[str]:
    changed = state.get("changed")
    return {str(k) for k in changed} if isinstance(changed, dict) else set()


def server_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")[:SLUG_MAX].strip("_")
    return slug or "server"


def _short_hash(text: str, n: int = 8) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:n]


@dataclass(frozen=True)
class ToolRef:
    """What a function name the model uses stands for."""

    resource_id: int
    resource_name: str
    tool: str
    scope: str = "program"


@dataclass
class Toolset:
    specs: list[dict] = field(default_factory=list)             # OpenAI function tools
    refs: dict[str, ToolRef] = field(default_factory=dict)      # exposed name -> ToolRef
    names: dict[tuple[int, str], str] = field(default_factory=dict)   # (resource id, tool) -> exposed name
    slugs: dict[int, str] = field(default_factory=dict)         # resource id -> slug
    dropped: list[str] = field(default_factory=list)            # "server: tool" beyond the per-program cap
    notices: list[str] = field(default_factory=list)


def assign_slugs(servers: list[dict]) -> dict[int, str]:
    """Slug per server. Shared servers choose first, so their tool names are the same for every
    program; a clash gives the later server a short stable hash of its id."""
    used: set[str] = set()
    out: dict[int, str] = {}
    for server in sorted(servers, key=lambda s: (s.get("scope") != "shared", s["id"])):
        slug = server_slug(server.get("name") or "")
        if slug in used:
            slug = slug[:SLUG_MAX - 5].rstrip("_") + "_" + _short_hash("resource:%s" % server["id"], 4)
        while slug in used:                 # only if two hashes collide
            slug = slug[:SLUG_MAX - 5].rstrip("_") + "_" + _short_hash(slug, 4)
        used.add(slug)
        out[server["id"]] = slug
    return out


def exposed_names(slug: str, tool_names: list[str]) -> dict[str, str]:
    """Function name for every tool of one server: ``mcp__<slug>__<tool>`` with the tool name
    sanitised to [a-zA-Z0-9_-]. Names that would be too long or that collide after sanitising
    are shortened and get a stable hash of the original name."""
    clean = {name: (re.sub(r"[^a-zA-Z0-9_-]", "_", name) or "tool") for name in tool_names}
    counts: dict[str, int] = {}
    for value in clean.values():
        counts[value] = counts.get(value, 0) + 1
    out: dict[str, str] = {}
    taken: set[str] = set()
    prefix = "%s%s__" % (TOOL_PREFIX, slug)
    for name in tool_names:
        candidate = prefix + clean[name]
        if len(candidate) > 64 or counts[clean[name]] > 1 or candidate in taken:
            tail = "_" + _short_hash(slug + "\0" + name)
            candidate = candidate[:64 - len(tail)].rstrip("_") + tail
        if candidate in taken or not TOOL_NAME_RE.match(candidate):
            continue
        taken.add(candidate)
        out[name] = candidate
    return out


def build_toolset(servers: list[dict], limit: int = MAX_TOOLS_PER_PROGRAM) -> Toolset:
    """``servers``: ``[{"id","name","scope","tools":[cached tool],"disabled":[names]}]`` in the
    order their tools should be offered. Pure function (no I/O)."""
    out = Toolset(slugs=assign_slugs(servers))
    for server in servers:
        slug = out.slugs[server["id"]]
        label = _one_line(server.get("name"), 60) or "MCP server"
        tools = [t for t in server.get("tools") or [] if isinstance(t, dict) and isinstance(t.get("name"), str)]
        names = exposed_names(slug, [t["name"] for t in tools])
        disabled = set(server.get("disabled") or [])
        for tool in tools:
            exposed = names.get(tool["name"])
            if exposed is None:
                continue
            out.names[(server["id"], tool["name"])] = exposed
            if tool["name"] in disabled:
                continue
            if len(out.specs) >= limit:
                out.dropped.append("%s: %s" % (label, tool["name"]))
                continue
            schema = tool.get("input_schema") if isinstance(tool.get("input_schema"), dict) else dict(PERMISSIVE_SCHEMA)
            description = "[MCP: %s] %s" % (label, str(tool.get("description") or "")[:MAX_DESCRIPTION])
            out.specs.append({"type": "function", "function": {
                "name": exposed, "description": description.strip(), "parameters": schema}})
            out.refs[exposed] = ToolRef(server["id"], str(server.get("name") or ""), tool["name"],
                                        str(server.get("scope") or "program"))
    return out


def format_result(result: Any) -> tuple[str, bool]:
    """``tools/call`` result → (text for the model, is_error)."""
    if not isinstance(result, dict):
        return "The MCP server returned a malformed result.", True
    parts: list[str] = []
    has_text = False
    content = result.get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
            has_text = has_text or bool(block["text"].strip())
        elif kind == "image":
            parts.append("[image omitted]")
        elif kind == "audio":
            parts.append("[audio omitted]")
        elif kind == "resource_link":
            parts.append("[resource: %s]" % _one_line(block.get("uri"), 500))
        elif kind == "resource":
            inner = block.get("resource") if isinstance(block.get("resource"), dict) else {}
            parts.append("[resource: %s]" % _one_line(inner.get("uri"), 500))
            if isinstance(inner.get("text"), str) and inner["text"].strip():
                parts.append(inner["text"])
                has_text = True
        elif isinstance(kind, str) and kind != "text":
            parts.append("[%s omitted]" % _one_line(kind, 40))
    structured = result.get("structuredContent")
    if not has_text and structured is not None:
        try:
            parts.append(json.dumps(structured, ensure_ascii=False, separators=(",", ":")))
        except (TypeError, ValueError, RecursionError):
            pass
    return "\n".join(p for p in parts if p), result.get("isError") is True


# =============================================================================================
# transports
# =============================================================================================
class Transport:
    """Carries JSON-RPC messages. ``handler`` (set by the session) is awaited for every message
    the server sends that is not the awaited response; what it returns is sent back."""

    label = "mcp"
    handler: Handler | None = None

    async def open(self, timeout: float) -> None:
        """Get ready for a fresh ``initialize`` (forget any earlier session)."""

    def set_protocol(self, version: str) -> None:
        pass

    async def request(self, message: dict, timeout: float) -> dict:
        raise NotImplementedError

    async def notify(self, message: dict, timeout: float) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        pass

    async def _handle(self, message: Any) -> dict | None:
        if self.handler is None or not isinstance(message, dict):
            return None
        try:
            return await self.handler(message)
        except Exception:                   # a handler bug must not break the transport
            log.exception("%s: handling a server message failed", self.label)
            return None


class _SseParser:
    """Incremental text/event-stream parser. ``feed`` returns the data of completed events."""

    def __init__(self, max_event: int) -> None:
        self.max_event = max_event
        self.buf = b""
        self.data: list[bytes] = []
        self.size = 0
        self.last_id: str | None = None
        self.retry_ms: int | None = None

    def feed(self, chunk: bytes) -> list[bytes]:
        self.buf += chunk
        if len(self.buf) + self.size > self.max_event + 4096:
            raise McpError("the MCP server sent an event larger than %d bytes" % self.max_event)
        hold = b""
        if self.buf.endswith(b"\r"):        # may be half of a CRLF
            self.buf, hold = self.buf[:-1], b"\r"
        text = self.buf.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        *lines, rest = text.split(b"\n")
        self.buf = rest + hold
        events: list[bytes] = []
        for line in lines:
            if not line:
                if self.data:
                    payload = b"\n".join(self.data)
                    if payload.strip():
                        events.append(payload)
                self.data, self.size = [], 0
                continue
            if line.startswith(b":"):
                continue
            name, _, value = line.partition(b":")
            if value.startswith(b" "):
                value = value[1:]
            if name == b"data":
                self.data.append(value)
                self.size += len(value) + 1
            elif name == b"id":
                if b"\x00" not in value:
                    self.last_id = value.decode("utf-8", "replace")
            elif name == b"retry":
                if value.isdigit():
                    self.retry_ms = int(value)
        return events


class HttpTransport(Transport):
    """Streamable HTTP (MCP 2025-03-26 and later)."""

    def __init__(self, http: Callable[[], aiohttp.ClientSession], url: str, headers: dict | None = None,
                 verify_tls: bool = True, *, max_message: int | None = None, max_stream: int | None = None):
        self._http = http
        self.url = url
        self.secret_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self.verify_tls = bool(verify_tls)
        self.max_message = max_message or MAX_MESSAGE_BYTES
        self.max_stream = max_stream or MAX_STREAM_BYTES
        self.session_id: str | None = None
        self.protocol: str | None = None
        self.label = "mcp http %s" % origin_of(url)[1]
        self._secrets = [v for v in self.secret_headers.values() if len(v) >= 6]

    async def open(self, timeout: float) -> None:
        self.session_id = None
        self.protocol = None

    def set_protocol(self, version: str) -> None:
        self.protocol = version

    def _headers(self, accept: str, body: bool) -> dict:
        headers = dict(self.secret_headers)
        headers["Accept"] = accept
        headers["Accept-Encoding"] = "identity"
        if body:
            headers["Content-Type"] = "application/json"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol:
            headers["MCP-Protocol-Version"] = self.protocol
        return headers

    def _error(self, text: str, **kw: Any) -> McpError:
        return McpError(scrub(text, self._secrets), **kw)

    async def _read(self, resp: aiohttp.ClientResponse, limit: int) -> bytes:
        declared = resp.content_length
        if declared is not None and declared > limit:
            resp.close()
            raise self._error("the MCP server's reply is larger than %d bytes" % limit)
        buf = bytearray()
        try:
            async for chunk in resp.content.iter_any():
                if len(buf) + len(chunk) > limit:
                    raise self._error("the MCP server's reply is larger than %d bytes" % limit)
                buf += chunk
        except asyncio.TimeoutError:        # before ClientError: aiohttp's ServerTimeoutError is both
            resp.close()
            raise
        except (aiohttp.ClientError, OSError):
            resp.close()
            raise self._error("the MCP server closed the connection before the reply was complete",
                              kind="transport") from None
        except BaseException:               # too large, cancelled: do not reuse the connection
            resp.close()
            raise
        return bytes(buf)

    async def _send(self, method: str, timeout: float, *, body: bytes | None = None,
                    accept: str = "application/json, text/event-stream",
                    extra: dict | None = None) -> aiohttp.ClientResponse:
        """One HTTP exchange. Redirects are followed only within the configured origin (the
        request carries secrets) and only when they keep the method and body (307/308)."""
        url = self.url
        client_timeout = aiohttp.ClientTimeout(total=None, sock_connect=min(max(timeout, 1.0), 20.0),
                                               sock_read=max(timeout, 1.0))
        for _ in range(MAX_REDIRECTS + 1):
            headers = self._headers(accept, body is not None)
            headers.update(extra or {})
            try:
                resp = await self._http().request(
                    method, url, data=body, headers=headers, allow_redirects=False, timeout=client_timeout,
                    **({} if self.verify_tls else {"ssl": False}))
            except asyncio.TimeoutError:
                raise self._error("the MCP server did not answer in time", kind="timeout") from None
            except aiohttp.ClientConnectorCertificateError as exc:
                raise self._error("TLS certificate verification failed for %s: %s" % (origin_of(url)[1], exc),
                                  kind="transport") from None
            except (aiohttp.ClientError, OSError) as exc:
                raise self._error("could not reach the MCP server at %s: %s" % (
                    origin_of(url)[1], str(exc) or exc.__class__.__name__), kind="transport") from None
            if resp.status not in (301, 302, 303, 307, 308):
                return resp
            target = urljoin(url, resp.headers.get("Location") or "")
            resp.release()
            if origin_of(target) != origin_of(self.url):
                raise self._error("the MCP server redirects to another origin (%s); not followed, because the "
                                  "request carries this resource's headers. Use the final URL."
                                  % origin_of(target)[1], kind="transport")
            if resp.status not in (307, 308):
                raise self._error("the MCP server answered with an HTTP %d redirect, which would drop the "
                                  "request; use the final URL." % resp.status, kind="transport")
            url = target
        raise self._error("too many redirects", kind="transport")

    async def _fail(self, resp: aiohttp.ClientResponse, sent_session: bool, initializing: bool) -> McpError:
        detail = ""
        with contextlib.suppress(Exception):
            raw = (await self._read(resp, MAX_ERROR_BYTES)).decode("utf-8", "replace")
            try:
                data = json.loads(raw)
                err = data.get("error") if isinstance(data, dict) else None
                detail = str(err.get("message") if isinstance(err, dict) else (err or ""))
            except (ValueError, RecursionError):
                detail = raw
        detail = _one_line(detail, 300)
        status = resp.status
        resp.release()
        if sent_session and not initializing and (status == 404 or (status == 400 and "session" in detail.lower())):
            return SessionLost("the MCP session expired")
        if status in (401, 403):
            text = "HTTP %d from the MCP server: access was refused; check this resource's headers" % status
        elif status == 405:
            text = ("HTTP 405 from the MCP server: this URL does not accept Streamable HTTP requests (the "
                    "old HTTP+SSE transport is not supported)")
        else:
            text = "HTTP %d from the MCP server" % status
        return self._error(text + (": " + detail if detail else ""), kind="transport")

    async def notify(self, message: dict, timeout: float) -> None:
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sent_session = bool(self.session_id)
        resp = await self._send("POST", timeout, body=body)
        if resp.status >= 400:
            raise await self._fail(resp, sent_session, False)
        resp.release()

    async def request(self, message: dict, timeout: float) -> dict:
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > self.max_message:
            raise self._error("the request is larger than %d bytes" % self.max_message)
        initializing = message.get("method") == "initialize"
        sent_session = bool(self.session_id)
        resp = await self._send("POST", timeout, body=body)
        if resp.status >= 400:
            raise await self._fail(resp, sent_session, initializing)
        if initializing:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                if len(sid) > 1024 or any(not 0x21 <= ord(c) <= 0x7E for c in sid):
                    resp.release()
                    raise self._error("the MCP server sent an invalid session id")
                self.session_id = sid
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if resp.status == 202 or (resp.status == 204):
            resp.release()
            raise self._error("the MCP server accepted the request but sent no answer")
        if ctype == "text/event-stream":
            return await self._stream(resp, message["id"], timeout)
        raw = await self._read(resp, self.max_message)
        resp.release()
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise self._error("the MCP server's reply is not JSON (content type %r)" % ctype) from None
        found = await self._dispatch(data, message["id"], timeout)
        if found is None:
            raise self._error("the MCP server's reply does not answer the request")
        return found

    async def _dispatch(self, data: Any, wait_id: Any, timeout: float) -> dict | None:
        """Route parsed messages: the response to ``wait_id`` is returned, the server's own
        requests are answered (a separate POST), everything else goes to the handler."""
        found = None
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict):
                continue
            if "method" not in item:
                if "id" in item and item["id"] == wait_id and not isinstance(item["id"], bool):
                    found = item
                continue
            reply = await self._handle(item)
            if reply is not None:
                with contextlib.suppress(McpError, asyncio.TimeoutError):
                    await asyncio.wait_for(self.notify(reply, min(timeout, 10.0)), min(timeout, 10.0))
        return found

    async def _stream(self, resp: aiohttp.ClientResponse, wait_id: Any, timeout: float) -> dict:
        parser = _SseParser(self.max_message)
        total = 0
        while True:
            try:
                async for chunk in resp.content.iter_any():
                    total += len(chunk)
                    if total > self.max_stream:
                        raise self._error("the MCP server's event stream is larger than %d bytes" % self.max_stream)
                    for payload in parser.feed(chunk):
                        try:
                            data = json.loads(payload.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError, RecursionError):
                            continue        # not a JSON-RPC message; ignore
                        found = await self._dispatch(data, wait_id, timeout)
                        if found is not None:
                            return found
            except asyncio.TimeoutError:
                raise self._error("the MCP server did not answer in time", kind="timeout") from None
            except (aiohttp.ClientError, OSError):
                pass                        # the connection dropped: resume below if we can
            finally:
                resp.close()
            # The stream ended without the answer. With an event id the server may have closed
            # the connection on purpose (polling): wait `retry`, then resume with a GET.
            if parser.last_id is None:
                raise self._error("the MCP server closed the event stream without answering", kind="transport")
            await asyncio.sleep(min(max((parser.retry_ms if parser.retry_ms is not None else 1000) / 1000, 0.01), 30))
            resp = await self._send("GET", timeout, accept="text/event-stream",
                                    extra={"Last-Event-ID": parser.last_id})
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if resp.status != 200 or ctype != "text/event-stream":
                status = resp.status
                resp.release()
                raise self._error("the MCP server closed the event stream without answering and does not "
                                  "resume it (HTTP %d)" % status, kind="transport")

    async def close(self) -> None:
        if not self.session_id:
            return
        with contextlib.suppress(Exception):
            resp = await asyncio.wait_for(self._send("DELETE", 3.0), 4.0)
            resp.release()
        self.session_id = None


class StdioTransport(Transport):
    """A server process supervised by the program's programd (which runs it as the program's user)."""

    def __init__(self, programd: Any, slug: str, sid: str, spec: dict):
        self.programd = programd
        self.slug = slug
        self.sid = sid
        self.spec = {"command": spec.get("command") or "", "args": list(spec.get("args") or []),
                     "env": dict(spec.get("env") or {}), "cwd": spec.get("cwd") or ""}
        self.label = "mcp stdio %s/%s" % (slug, sid)

    def _programd_error(self, exc: ProgramdError) -> McpError:
        if exc.status == 503:
            return McpError("the program's desktop is not running or its tool daemon is not reachable",
                            kind="transport")
        return McpError(_one_line(exc.message, 400) or "tool daemon error", kind="transport")

    def _gone(self, out: dict) -> str:
        text = _one_line(out.get("error"), 300) or "the MCP server process is not running"
        stderr = str(out.get("stderr") or "").strip()
        if stderr:
            text += ". Last output: " + _one_line(stderr[-600:], 600)
        return text

    async def open(self, timeout: float) -> None:
        try:
            await self.programd.mcp_start(self.slug, {"id": self.sid, **self.spec})
        except ProgramdError as exc:
            raise self._programd_error(exc) from None

    async def _exchange(self, send: list, wait_id: Any, timeout: float) -> dict:
        try:
            out = await self.programd.mcp_request(self.slug, self.sid, send, wait_id, timeout)
        except ProgramdError as exc:
            raise self._programd_error(exc) from None
        if not isinstance(out, dict):
            raise McpError("the tool daemon returned a malformed reply", kind="transport")
        return out

    async def notify(self, message: dict, timeout: float) -> None:
        out = await self._exchange([message], None, timeout)
        if out.get("dead"):
            raise SessionLost(self._gone(out))

    async def request(self, message: dict, timeout: float) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        send: list = [message]
        first = True
        while True:
            out = await self._exchange(send, message["id"], max(0.05, deadline - loop.time()))
            if out.get("dead"):
                if first and not out.get("delivered"):
                    raise SessionLost(self._gone(out))
                raise McpError(self._gone(out), kind="transport")
            first = False
            send = []
            for item in out.get("messages") or []:
                reply = await self._handle(item)
                if reply is not None:
                    send.append(reply)
            response = out.get("response")
            if isinstance(response, dict):
                if send:
                    with contextlib.suppress(McpError):
                        await self._exchange(send, None, 10.0)
                return response
            if out.get("timeout") or loop.time() >= deadline:
                raise McpError("the MCP server did not answer in time", kind="timeout")

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.programd.mcp_stop(self.slug, self.sid), 10)


# =============================================================================================
# session: lifecycle + tools, shared by both transports
# =============================================================================================
class McpSession:
    def __init__(self, transport: Transport, on_list_changed: Callable[[], None] | None = None):
        self.transport = transport
        self.transport.handler = self._incoming
        self.on_list_changed = on_list_changed
        self.initialized = False
        self.server: dict = {}
        self.fingerprint = ""
        self._seq = 0
        self._init_lock = asyncio.Lock()
        self._bg: set[asyncio.Task] = set()

    async def _incoming(self, message: dict) -> dict | None:
        method = message.get("method")
        if not isinstance(method, str):
            return None
        if "id" in message:
            if method == "ping":
                return {"jsonrpc": "2.0", "id": message["id"], "result": {}}
            # sampling/createMessage, roots/list, elicitation/create …: not offered.
            return {"jsonrpc": "2.0", "id": message["id"],
                    "error": {"code": -32601, "message": "Method not found: %s" % method[:100]}}
        if method == "notifications/tools/list_changed" and self.on_list_changed is not None:
            try:
                self.on_list_changed()
            except Exception:
                log.exception("list_changed callback failed")
        return None

    def _cancel_later(self, request_id: int, method: str, reason: str) -> None:
        """Tell the server we stopped waiting (best effort, never awaited by the caller)."""
        if method == "initialize" or not self.initialized:
            return

        async def send() -> None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.transport.notify(
                    {"jsonrpc": "2.0", "method": "notifications/cancelled",
                     "params": {"requestId": request_id, "reason": reason}}, 5.0), 6.0)

        task = asyncio.get_running_loop().create_task(send())
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _rpc(self, method: str, params: dict | None, deadline: float) -> dict:
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise McpError("the MCP server did not answer in time", kind="timeout")
        self._seq += 1
        request_id = self._seq
        message: dict = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        try:
            response = await asyncio.wait_for(self.transport.request(message, remaining), remaining)
        except asyncio.TimeoutError:
            self._cancel_later(request_id, method, "timed out")
            raise McpError("the MCP server did not answer %s within %d s" % (method, max(1, round(remaining))),
                           kind="timeout") from None
        except McpError as exc:
            if exc.kind == "timeout":
                self._cancel_later(request_id, method, "timed out")
            raise
        except asyncio.CancelledError:
            self._cancel_later(request_id, method, "cancelled")
            raise
        if not isinstance(response, dict):
            raise McpError("the MCP server sent a malformed response")
        if response.get("error") is not None:
            err = response["error"] if isinstance(response["error"], dict) else {}
            code = err.get("code") if isinstance(err.get("code"), int) else None
            raise McpError("MCP error%s: %s" % (" %d" % code if code is not None else "",
                                                _one_line(err.get("message"), 500) or "unknown error"),
                           kind="rpc", code=code)
        result = response.get("result")
        if not isinstance(result, dict):
            raise McpError("the MCP server sent a response without a result")
        return result

    async def _ensure(self, deadline: float) -> None:
        async with self._init_lock:
            if self.initialized:
                return
            loop = asyncio.get_running_loop()
            remaining = max(0.05, deadline - loop.time())
            try:
                await asyncio.wait_for(self.transport.open(remaining), remaining)
            except asyncio.TimeoutError:
                raise McpError("starting the MCP server timed out", kind="timeout") from None
            result = await self._rpc("initialize", {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": dict(CLIENT_INFO)}, deadline)
            version = result.get("protocolVersion")
            if version not in SUPPORTED_VERSIONS:
                raise McpError("the MCP server speaks protocol version %s, which is not supported (supported: %s)"
                               % (_one_line(version, 40) or "?", ", ".join(SUPPORTED_VERSIONS)))
            info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
            self.server = {"name": _one_line(info.get("name"), 200), "version": _one_line(info.get("version"), 100),
                           "protocol": version}
            self.transport.set_protocol(version)
            remaining = max(0.05, deadline - loop.time())
            try:
                await asyncio.wait_for(
                    self.transport.notify({"jsonrpc": "2.0", "method": "notifications/initialized"}, remaining),
                    remaining)
            except asyncio.TimeoutError:
                raise McpError("the MCP server did not accept the initialized notification in time",
                               kind="timeout") from None
            self.initialized = True

    async def request(self, method: str, params: dict | None, timeout: float) -> dict:
        """Initialise if needed and send one request. A lost session (nothing was processed) is
        re-initialised once and the request repeated."""
        deadline = asyncio.get_running_loop().time() + timeout
        for attempt in (1, 2):
            try:
                await self._ensure(deadline)
                return await self._rpc(method, params, deadline)
            except SessionLost as exc:
                self.initialized = False
                if attempt == 2:
                    raise McpError(str(exc), kind="transport") from None
        raise AssertionError("unreachable")

    async def connect(self, timeout: float) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        for attempt in (1, 2):
            try:
                await self._ensure(deadline)
                return self.server
            except SessionLost as exc:
                self.initialized = False
                if attempt == 2:
                    raise McpError(str(exc), kind="transport") from None
        raise AssertionError("unreachable")

    async def list_tools(self, timeout: float) -> list:
        """Every page of ``tools/list`` (raw, as the server sent them)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        tools: list = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            params = {"cursor": cursor} if cursor is not None else None
            result = await self.request("tools/list", params, max(0.05, deadline - loop.time()))
            page = result.get("tools")
            if isinstance(page, list):
                tools.extend(page)
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen or len(tools) >= MAX_LISTED_TOOLS:
                break
            seen.add(cursor)
        return tools

    async def call_tool(self, name: str, arguments: dict, timeout: float) -> dict:
        return await self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout)

    async def close(self) -> None:
        # Cancellation notices for requests that were just abandoned go out first.
        pending = list(self._bg)
        if pending:
            await asyncio.wait(pending, timeout=2)
        self.initialized = False
        for task in list(self._bg):
            task.cancel()
        await self.transport.close()


# =============================================================================================
# manager (ctx.mcp)
# =============================================================================================
class McpManager:
    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.cache_ttl = CACHE_TTL_S
        self.discovery_timeout = DISCOVERY_TIMEOUT_S
        self._sessions: dict[tuple[int, int], McpSession] = {}
        self._later: list[tuple[int, int, dict]] = []      # what save_later writes
        self._calls: dict[int, set[asyncio.Task]] = {}
        self._discovering: dict[tuple[int, int], asyncio.Task] = {}
        self._gave_up: set[tuple[int, int]] = set()     # a run already waited in vain for this discovery
        self._ending: dict[tuple[int, int], asyncio.Task] = {}   # sessions being closed, by key
        self._bg: set[asyncio.Task] = set()
        self._http_session: aiohttp.ClientSession | None = None
        self._closing = False

    # -- plumbing ---------------------------------------------------------------------------
    def _http(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(), headers={"User-Agent": "cybertron-mcp/%s" % __version__})
        return self._http_session

    def _spawn(self, coro: Awaitable) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)   # type: ignore[arg-type]
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task

    def _row(self, resource_id: int) -> dict | None:
        return self.ctx.db.one("SELECT * FROM resources WHERE id=? AND kind='mcp'", (resource_id,))

    def rows_for_program(self, program_id: int | None) -> list[dict]:
        """MCP resources that apply to a program: its own first, then the shared ones shared with it
        (audience.py). None/0: every shared one (the settings view, not a program)."""
        if not program_id:
            return self.ctx.db.q("SELECT * FROM resources WHERE kind='mcp' AND program_id=0 ORDER BY id")
        return audience.filter_resources(self.ctx.db, self.ctx.db.q(
            "SELECT * FROM resources WHERE kind='mcp' AND program_id IN (?, 0) ORDER BY (program_id=0), id", (program_id,)), program_id)

    def allowed(self, row: dict, program_id: int) -> bool:
        """May ``program_id`` use this resource row right now: its own, or shared with it."""
        owner = int(row.get("program_id") or 0)
        if owner:
            return owner == int(program_id)
        return audience.allows(self.ctx.db, audience.RESOURCE, row["id"], program_id)

    def _publish(self, row: dict) -> None:
        try:
            self.ctx.events.publish("resources.updated", {"program_id": row.get("program_id") or None})
        except Exception:
            log.exception("publishing resources.updated failed")

    def _state(self, resource_id: int, program_id: int) -> dict:
        row = self._row(resource_id)
        return load_state(row, program_id) if row is not None else {"tools": []}

    def _save_state(self, resource_id: int, program_id: int, **changes: Any) -> dict:
        """Update the connection state of a resource. A command (stdio) server's state belongs
        to one program's instance and is stored under that program (``program_id``, or the owner of a
        per-program resource); an HTTP server has one state."""
        row = self._row(resource_id)
        if row is None:
            return {}
        if maintenance(self.ctx):           # a server can say at any time that its tools have changed
            self._later.append((resource_id, program_id, changes))
            return {**load_state(row, program_id), **changes}
        if load_config(row).get("transport") != "stdio":
            state = load_state(row)
            before = serialize.dumps(state)
            state.update(changes)
            after = serialize.dumps(state)
            if after != before:
                self.ctx.db.x("UPDATE resources SET mcp_state=? WHERE id=?", (after, resource_id))
                self._publish(row)
            return state
        owner = int(row.get("program_id") or program_id or 0)
        state = load_state(row, owner)
        if not owner:
            state.update(changes)           # no instance to remember it for
            return state
        before = serialize.dumps(state)
        state.update(changes)
        if serialize.dumps(state) != before:
            state["updated_ts"] = time.time()
            raw = serialize.loads(row.get("mcp_state"), {})
            raw = raw if isinstance(raw, dict) else {}
            per = raw.get("programs") if isinstance(raw.get("programs"), dict) else {}
            per[str(owner)] = state
            raw["programs"] = per               # other keys (the seed pins) stay
            self.ctx.db.x("UPDATE resources SET mcp_state=? WHERE id=?", (serialize.dumps(raw), resource_id))
            self._publish(row)
        return state

    def save_later(self) -> None:
        """What could not be written while storage.py copied the database."""
        later, self._later = self._later, []
        for resource_id, program_id, changes in later:
            self._save_state(resource_id, program_id, **changes)

    def invalidate(self, resource_id: int, program_id: int = 0) -> None:
        """The server said its tool list changed: list again before the next run."""
        if not self._state(resource_id, program_id).get("stale"):
            self._save_state(resource_id, program_id, stale=True)

    def forget_program(self, program_id: int) -> None:
        """The program is gone: drop the state of its instances of shared command servers."""
        for row in self.ctx.db.q("SELECT * FROM resources WHERE kind='mcp' AND program_id=0"):
            raw = serialize.loads(row.get("mcp_state"), {})
            per = raw.get("programs") if isinstance(raw, dict) else None
            if isinstance(per, dict) and per.pop(str(program_id), None) is not None:
                self.ctx.db.x("UPDATE resources SET mcp_state=? WHERE id=?", (serialize.dumps(raw), row["id"]))

    def _needs_refresh(self, row: dict, program_id: int = 0) -> bool:
        state = load_state(row, program_id)
        if state.get("last_error"):
            # A server whose discovery just failed is left alone for a while (retry_ts), so a
            # dead server does not delay every run; an error from a call has no retry_ts.
            retry = state.get("retry_ts")
            return not (isinstance(retry, (int, float)) and time.time() < retry)
        if state.get("stale") or not state.get("fetched_ts"):
            return True
        try:
            return time.time() - float(state["fetched_ts"]) > self.cache_ttl
        except (TypeError, ValueError):
            return True

    def _session(self, program: dict | None, row: dict) -> McpSession:
        cfg = load_config(row)
        if vault.any_unreadable(cfg.get("headers")) or vault.any_unreadable(cfg.get("env")):
            raise McpError("the secrets of this MCP server are stored encrypted and cannot be read now. Settings > Stored "
                           "secrets says why and what to do", kind="transport")
        program_id = int(program["id"]) if program else 0
        slug = str(program["slug"]) if program else ""
        key = (program_id, int(row["id"]))
        mark = fingerprint(cfg, slug)
        session = self._sessions.get(key)
        if session is not None and session.fingerprint == mark:
            return session
        if session is not None:
            self._drop_session(key, session)
        resource_id = int(row["id"])
        if cfg.get("transport") == "stdio":
            if not program:
                raise McpError("a command (stdio) MCP server runs as a program's user: choose a program to "
                               "test it with", kind="transport")
            transport: Transport = StdioTransport(self.ctx.programd, slug, "r%d" % resource_id, cfg)
        else:
            transport = HttpTransport(self._http, str(cfg.get("url") or ""), cfg.get("headers") or {},
                                      cfg.get("verify_tls", True) is not False)
        session = McpSession(transport, on_list_changed=lambda: self.invalidate(resource_id, program_id))
        session.fingerprint = mark
        self._sessions[key] = session
        return session

    def _drop_session(self, key: tuple[int, int], session: McpSession) -> asyncio.Task:
        """End a session in the background (for a command server: stop its process). The next
        user of the same (program, resource) waits for that first (``_ready_session``), because a
        new process is started under the same programd id."""
        if self._sessions.get(key) is session:
            self._sessions.pop(key, None)
        previous = self._ending.get(key)

        async def end() -> None:
            if previous is not None and not previous.done():
                with contextlib.suppress(Exception):
                    await previous
            await self._close_session(session)

        task = self._spawn(end())
        self._ending[key] = task
        task.add_done_callback(lambda t, k=key: self._ending.pop(k, None) if self._ending.get(k) is t else None)
        return task

    async def _ready_session(self, program: dict | None, row: dict) -> McpSession:
        session = self._session(program, row)
        ending = self._ending.get((int(program["id"]) if program else 0, int(row["id"])))
        if ending is not None and not ending.done():
            await asyncio.wait({ending}, timeout=12)
        return session

    def _hung(self, session: McpSession | None, exc: McpError) -> bool:
        """A command server that was up and then stopped answering: only a new process helps."""
        return (session is not None and exc.kind == "timeout" and session.initialized
                and isinstance(session.transport, StdioTransport))

    @staticmethod
    async def _close_session(session: McpSession) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(session.close(), 12)

    # -- discovery ----------------------------------------------------------------------------
    async def discover(self, program: dict | None, row: dict, timeout: float | None = None) -> dict:
        """Connect, list the tools and store the cache. Never raises for a failing server: the
        returned state carries ``last_error``."""
        cfg = load_config(row)
        resource_id = int(row["id"])
        program_id = int(program["id"]) if program else 0
        timeout = float(timeout or cfg.get("timeout_seconds") or DEFAULT_TIMEOUT_S)
        secrets = secret_values(cfg)
        session: McpSession | None = None
        try:
            session = await self._ready_session(program, row)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            server = dict(await session.connect(timeout))
            raw = await session.list_tools(max(0.05, deadline - loop.time()))
        except McpError as exc:
            error = scrub(_one_line(str(exc), 600), secrets) or "failed"
            log.info("mcp resource %s (%s): %s", resource_id, row.get("name"), error)
            if self._hung(session, exc):
                self._drop_session((program_id, resource_id), session)
            return self._failed(resource_id, program_id, error)
        except asyncio.CancelledError:
            raise
        except Exception as exc:            # a bug here must not take a run down
            log.exception("mcp discovery for resource %s failed", resource_id)
            return self._failed(resource_id, program_id, "internal error: %s" % exc.__class__.__name__)
        tools, dropped = sanitize_tools(raw)
        if dropped:
            log.warning("mcp resource %s (%s): %d tool(s) beyond the limit of %d were dropped",
                        resource_id, row.get("name"), dropped, MAX_TOOLS_PER_SERVER)
        before = self._state(resource_id, program_id)
        seed = before.get("pins")
        if not isinstance(seed, dict):
            seed = self._seed_pins(resource_id)
        pins, changed, newly = compare_pins(seed, before.get("changed"),
                                            raw_digests(raw, [t["name"] for t in tools]))
        state = self._save_state(resource_id, program_id, tools=tools, dropped=dropped, server=server, last_error="",
                                 error_at=None, stale=False, fetched_at=serialize.now_iso(), fetched_ts=time.time(),
                                 fails=0, retry_ts=None, pins=pins, changed=changed)
        if newly:
            self._definitions_changed(row, program_id, newly,
                                      new=[n for n in newly if not isinstance(seed, dict) or n not in seed])
        return state

    # -- pinned definitions -------------------------------------------------------------------
    def _seed_pins(self, resource_id: int) -> dict | None:
        """A command server's instance that has no pins of its own starts from the pins kept when
        the connection settings changed (``carry_pins``), if any."""
        row = self._row(resource_id)
        if row is None or load_config(row).get("transport") != "stdio":
            return None
        raw = serialize.loads(row.get("mcp_state"), {})
        seed = raw.get("pins") if isinstance(raw, dict) else None
        return dict(seed) if isinstance(seed, dict) else None

    def _state_programs(self, row: dict, program_id: int) -> list[int]:
        """The programs a state of this resource applies to: a command server's state is one
        program's instance; an HTTP server's state serves every program that has the resource."""
        owner = int(row.get("program_id") or 0)
        if owner:
            return [owner]
        if load_config(row).get("transport") == "stdio":
            return [int(program_id)] if program_id else []
        return [int(r["id"]) for r in self.ctx.db.q("SELECT id FROM programs ORDER BY id")
                if audience.allows(self.ctx.db, audience.RESOURCE, row["id"], int(r["id"]))]

    def _definitions_changed(self, row: dict, program_id: int, names: list[str], new: list[str] | None = None) -> None:
        """Tools of this server changed their definition: drop their ALWAYS ALLOW grants and
        tell the audit log. (They are left out of runs while ``state["changed"]`` names them.)"""
        removed_from: dict[int, str] = {}           # program id -> slug
        try:
            for target in self._state_programs(row, program_id):
                exposed = set((self.describe(target).get(row["id"]) or {}).get("names", {}).get(n) for n in names) - {None}
                program = self.ctx.db.one("SELECT id, slug, allowed_tools FROM programs WHERE id=?", (target,))
                allowed = serialize.loads(program.get("allowed_tools"), []) if program else []
                if not program or not isinstance(allowed, list) or not exposed & set(allowed):
                    continue
                kept = [n for n in allowed if n not in exposed]
                self.ctx.db.x("UPDATE programs SET allowed_tools=? WHERE id=?", (serialize.dumps(kept), target))
                removed_from[target] = program["slug"]
                with contextlib.suppress(Exception):
                    self.ctx.audit.log("system", "approval.grants_removed", {
                        "slug": program["slug"], "tools": sorted(exposed & set(allowed)),
                        "reason": "MCP tool definition changed"})
        finally:
            # Only now, so that what depends on all of them (teams.py) is worked out once.
            programs = getattr(self.ctx, "programs", None)
            for target in removed_from if programs is not None else ():
                with contextlib.suppress(Exception):
                    programs.publish(target)
        slug = None
        if load_config(row).get("transport") == "stdio" and program_id:
            found = self.ctx.db.one("SELECT slug FROM programs WHERE id=?", (int(program_id),))
            slug = found["slug"] if found else None
        log.warning("mcp resource %s (%s): tool definition changed: %s", row["id"], row.get("name"), ", ".join(names))
        with contextlib.suppress(Exception):
            self.ctx.audit.log("system", "mcp.tool_changed", {"resource": row.get("name"), "id": row["id"],
                                                               "tools": names, "new": list(new or []),
                                                               "slug": slug, "grants_removed": list(removed_from.values())})

    def changed_tool(self, program_id: int, ref: ToolRef) -> str | None:
        """The error for a call to a tool whose definition changed and was not accepted yet."""
        row = self._row(ref.resource_id)
        if row is None or ref.tool not in changed_names(load_state(row, program_id)):
            return None
        return ('The definition of the tool "%s" of MCP server "%s" has changed since it was accepted. It cannot '
                "be used until the user accepts the new definition under Resources."
                % (ref.tool, _one_line(ref.resource_name, 60) or "MCP server"))

    def accept_changes(self, row: dict, program_id: int | None, digests: dict[str, str]) -> tuple[list[str], list[str]]:
        """Accept the definitions the user was shown: ``digests`` = ``{tool name: digest}`` as the
        API reported them. A tool is pinned only where its pending definition still has that
        digest, so a definition that changed again after the page was loaded is never accepted
        unseen. A command server: the instance of ``program_id``, or (None, the shared list) every
        instance whose pending definition is the one shown. Returns ``(accepted, stale)``; when
        any name is stale nothing is accepted."""
        resource_id = int(row["id"])
        accepted: list[str] = []
        with self.ctx.db.tx():
            fresh = self._row(resource_id)
            if fresh is None:
                return [], []
            raw = serialize.loads(fresh.get("mcp_state"), {})
            raw = raw if isinstance(raw, dict) else {}
            if load_config(fresh).get("transport") == "stdio":
                per = raw.get("programs") if isinstance(raw.get("programs"), dict) else {}
                owner = int(fresh.get("program_id") or program_id or 0)
                states = [per[k] for k in per if isinstance(per[k], dict) and (not owner or k == str(owner))]
            else:
                states = [raw]
            pending = [state.get("changed") if isinstance(state.get("changed"), dict) else {} for state in states]
            stale = sorted(name for name, digest in digests.items()
                           if not any(changed.get(name) == digest for changed in pending))
            if stale:
                return [], stale
            for state, changed in zip(states, pending):
                pins = state.get("pins") if isinstance(state.get("pins"), dict) else {}
                for name, digest in digests.items():
                    if changed.get(name) == digest:
                        pins[name] = changed.pop(name)
                        if name not in accepted:
                            accepted.append(name)
                if len(pins) > MAX_PINS:
                    pins = dict(list(pins.items())[-MAX_PINS:])
                state["pins"], state["changed"] = pins, changed
            if accepted:
                self.ctx.db.x("UPDATE resources SET mcp_state=? WHERE id=?", (serialize.dumps(raw), resource_id))
        if accepted:
            self._publish(row)
        return accepted, []

    def _failed(self, resource_id: int, program_id: int, error: str) -> dict:
        """Record a failed discovery; the next attempt waits 60 s, doubling up to 5 minutes."""
        try:
            fails = int(self._state(resource_id, program_id).get("fails") or 0) + 1
        except (TypeError, ValueError):
            fails = 1
        pause = min(RETRY_MAX_S, RETRY_MIN_S * 2 ** min(fails - 1, 8))
        return self._save_state(resource_id, program_id, last_error=error, error_at=serialize.now_iso(),
                                fails=fails, retry_ts=time.time() + pause)

    async def _refresh(self, program: dict, row: dict, wait: float) -> str | None:
        """Refresh one server's cache for a run, waiting at most ``wait`` seconds. Returns a
        notice for the user when the server's tools are unavailable."""
        key = (int(program["id"]), int(row["id"]))
        name = _one_line(row.get("name"), 60) or "MCP server"
        task = self._discovering.get(key)
        if task is None or task.done():
            task = self._spawn(self.discover(program, row))
            self._discovering[key] = task
            self._gave_up.discard(key)

            def finished(t: asyncio.Task, k: tuple[int, int] = key) -> None:
                if self._discovering.get(k) is t:
                    self._discovering.pop(k, None)
                    self._gave_up.discard(k)

            task.add_done_callback(finished)
        elif key in self._gave_up:
            # An earlier run already waited for this very attempt: do not hold up another one.
            return ('MCP server "%s" is still being contacted, so its tools are not available in this run.' % name)
        done, _ = await asyncio.wait({task}, timeout=wait)
        if not done:
            # The connection attempt goes on in the background (a first `npx` start can take a
            # while); the run does not wait for it.
            self._gave_up.add(key)
            return ('MCP server "%s" did not answer within %d s, so its tools are not available in this run. '
                    "It is still being contacted and may be available in the next one." % (name, round(wait)))
        if task.cancelled() or task.exception() is not None:
            return 'MCP server "%s" is unavailable; its tools were left out of this run.' % name
        error = (task.result() or {}).get("last_error")
        if error:
            return 'MCP server "%s" is unavailable, so its tools were left out of this run: %s' % (name, error)
        return None

    def _servers(self, rows: list[dict], program_id: int | None, skip: set[int] | None = None) -> list[dict]:
        """Input for build_toolset. A command server contributes the tool list of ``program_id``'s
        own instance only."""
        out = []
        for row in rows:
            cfg, state = load_config(row), load_state(row, program_id)
            usable = (cfg.get("enabled") is not False and not state.get("last_error")
                      and row["id"] not in (skip or ()))
            changed = changed_names(state)
            out.append({"id": row["id"], "name": row.get("name") or "", "scope": "shared" if not row.get("program_id") else "program",
                        "tools": [t for t in state["tools"] if t.get("name") not in changed] if usable else [],
                        "all_tools": state["tools"], "changed": sorted(changed) if usable else [],
                        "disabled": cfg.get("disabled_tools") or [], "enabled": cfg.get("enabled") is not False})
        return out

    async def toolset(self, program: dict, *, refresh: bool = True, wait: float | None = None) -> Toolset:
        """The MCP tools one run of ``program`` may use. Servers without a (fresh) cache are asked
        first, each for at most ``wait`` seconds; a server that fails is left out with a notice."""
        program_id = int(program["id"])
        rows = self.rows_for_program(program_id)
        notices: list[str] = []
        skip: set[int] = set()
        if refresh:
            active = [row for row in rows if load_config(row).get("enabled") is not False]
            due = [row for row in active if self._needs_refresh(row, program_id)]
            for row in active:
                # Failed a moment ago and not tried again yet: left out, with the known reason.
                error = load_state(row, program_id).get("last_error")
                if error and row not in due:
                    skip.add(row["id"])
                    notices.append('MCP server "%s" is unavailable, so its tools were left out of this run: %s '
                                   "(it is tried again in a few minutes, or at once with TEST CONNECTION)"
                                   % (_one_line(row.get("name"), 60) or "MCP server", error))
            if due:
                wait = self.discovery_timeout if wait is None else wait
                results = await asyncio.gather(*(self._refresh(program, row, wait) for row in due))
                for row, notice in zip(due, results):
                    if notice:
                        notices.append(notice)
                        skip.add(row["id"])
                rows = self.rows_for_program(program["id"])
        servers = self._servers(rows, program_id, skip)
        out = build_toolset(servers)
        for server in servers:
            if server.get("changed") and server.get("enabled"):
                shown = ", ".join(server["changed"][:8]) + (" …" if len(server["changed"]) > 8 else "")
                notices.append('MCP server "%s" changed the definition of %s since it was accepted (%s), so %s left '
                               "out until you accept the new definition under Resources."
                               % (_one_line(server.get("name"), 60) or "MCP server",
                                  "a tool" if len(server["changed"]) == 1 else "%d tools" % len(server["changed"]),
                                  shown, "it is" if len(server["changed"]) == 1 else "they are"))
        if out.dropped:
            log.warning("program %s: %d MCP tool(s) beyond the limit of %d were not offered", program.get("slug"),
                        len(out.dropped), MAX_TOOLS_PER_PROGRAM)
            shown = ", ".join(out.dropped[:8]) + (" …" if len(out.dropped) > 8 else "")
            notices.append("This program has more than %d MCP tools; %d were left out of this run (%s). Switch "
                           "off tools you do not need under Resources." % (MAX_TOOLS_PER_PROGRAM, len(out.dropped), shown))
        out.notices = notices
        return out

    def slug_owners(self, program_id: int) -> dict[str, int]:
        """``{server slug: resource id}`` as function names resolve for ``program_id`` right now."""
        return {info["slug"]: rid for rid, info in self.describe(program_id).items()}

    def describe(self, program_id: int | None) -> dict[int, dict]:
        """For the API and the prompt: ``{resource id: {"slug", "names": {tool: function name}}}``
        over the resources that apply to ``program_id`` (None/0: the shared ones only)."""
        servers = self._servers(self.rows_for_program(program_id), program_id)
        for server in servers:
            server["tools"] = server["all_tools"]
        built = build_toolset(servers, limit=10 ** 9)
        out: dict[int, dict] = {}
        for server in servers:
            out[server["id"]] = {"slug": built.slugs[server["id"]],
                                 "names": {tool: name for (rid, tool), name in built.names.items()
                                           if rid == server["id"]}}
        return out

    # -- calling ------------------------------------------------------------------------------
    async def call(self, program: dict, ref: ToolRef, args: dict) -> dict:
        """Run one tool call. Returns ``{"ok": bool, "text": str}``; raises only CancelledError."""
        row = self._row(ref.resource_id)
        label = _one_line(ref.resource_name, 60) or "MCP server"
        # Checked on every call, not only when the run's tool list was built: a program taken
        # out of a shared server's audience mid-run loses it with its next call.
        if row is None or not self.allowed(row, int(program["id"])):
            return {"ok": False, "text": 'MCP server "%s" is no longer configured for this program.' % label}
        cfg = load_config(row)
        if cfg.get("enabled") is False:
            return {"ok": False, "text": 'MCP server "%s" has been switched off.' % label}
        if ref.tool in (cfg.get("disabled_tools") or []):
            return {"ok": False, "text": 'The tool "%s" of MCP server "%s" has been switched off.' % (ref.tool, label)}
        blocked = self.changed_tool(int(program["id"]), ref)
        if blocked:
            return {"ok": False, "text": blocked}
        # Header values and a command server's env values alike: never in a result or an error.
        secrets = secret_values(cfg)
        timeout = float(cfg.get("timeout_seconds") or DEFAULT_TIMEOUT_S)
        program_id = int(program["id"])
        try:
            session = await self._ready_session(program, row)
        except McpError as exc:
            return {"ok": False, "text": 'MCP server "%s" failed: %s' % (label, scrub(str(exc), secrets))}
        inner = asyncio.ensure_future(session.call_tool(ref.tool, args, timeout))
        self._calls.setdefault(program_id, set()).add(inner)
        try:
            result = await inner
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if inner.cancelled() and not (current is not None and current.cancelling() > 0):
                # stop_program() cancelled the call (pause, kill switch, reset), not our caller.
                return {"ok": False, "text": 'The call to MCP server "%s" was cancelled because the program was '
                                             "paused or stopped. It may or may not have taken effect." % label}
            inner.cancel()
            raise
        except McpError as exc:
            text = scrub(_one_line(str(exc), 800), secrets)
            if exc.kind == "transport":
                self._save_state(ref.resource_id, program_id, last_error=text, error_at=serialize.now_iso())
            if self._hung(session, exc):
                # Alive but silent: stop it, so the next use starts a new process instead of
                # waiting out the full timeout on the stuck one again.
                self._drop_session((program_id, ref.resource_id), session)
            if exc.kind == "rpc":
                return {"ok": False, "text": text}
            return {"ok": False, "text": 'MCP server "%s" failed: %s' % (label, text)}
        except Exception as exc:
            log.exception("mcp call %s on resource %s failed", ref.tool, ref.resource_id)
            return {"ok": False, "text": 'MCP server "%s" failed: internal error (%s)' % (label, exc.__class__.__name__)}
        finally:
            calls = self._calls.get(program_id)
            if calls is not None:
                calls.discard(inner)
                if not calls:
                    self._calls.pop(program_id, None)
        text, is_error = format_result(result)
        return {"ok": not is_error, "text": clip(scrub(text, secrets))}

    async def test(self, row: dict, program: dict | None) -> dict:
        """The test route: connect, list tools, store the cache."""
        cfg = load_config(row)
        key = (int(program["id"]) if program else 0, int(row["id"]))
        if cfg.get("transport") == "stdio":
            # Always a fresh process: the way out when a running server stopped answering.
            session = self._sessions.get(key)
            if session is not None:
                await asyncio.wait({self._drop_session(key, session)}, timeout=12)
        state = await self.discover(program, row, float(cfg.get("timeout_seconds") or DEFAULT_TIMEOUT_S))
        if program is None:                     # a program-less session exists only for this test
            session = self._sessions.pop(key, None)
            if session is not None:
                self._spawn(self._close_session(session))
        error = state.get("last_error") or ""
        return {"ok": not error, "server": (state.get("server") or None) if not error else None,
                "error": error or None}

    # -- stopping -----------------------------------------------------------------------------
    async def stop_program(self, program_id: int, slug: str | None = None) -> None:
        """Cancel the program's in-flight MCP calls, end its sessions and stop its stdio servers."""
        cancelled = list(self._calls.get(program_id, ()))
        for key, task in list(self._discovering.items()):
            if key[0] == program_id:
                cancelled.append(task)
        for task in cancelled:
            task.cancel()
        if cancelled:                       # let them unwind (and tell the server) before closing
            await asyncio.wait(cancelled, timeout=2)
        sessions = [self._sessions.pop(key) for key in list(self._sessions) if key[0] == program_id]
        had_stdio = any(isinstance(s.transport, StdioTransport) for s in sessions)
        if slug is None:
            slug = next((s.transport.slug for s in sessions if isinstance(s.transport, StdioTransport)), None)
        jobs: list[Awaitable] = [self._close_session(s) for s in sessions if not isinstance(s.transport, StdioTransport)]
        if slug and (had_stdio or self._has_stdio(program_id)):
            jobs.append(self._stop_programd(slug))
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    def _has_stdio(self, program_id: int) -> bool:
        try:
            # Every shared one, not only those shared with the program now: a process started before
            # an audience change (or a restart) must be stopped too.
            rows = self.ctx.db.q("SELECT * FROM resources WHERE kind='mcp' AND program_id IN (?, 0)", (program_id,))
            return any(load_config(row).get("transport") == "stdio" for row in rows)
        except Exception:
            return False

    async def _stop_programd(self, slug: str) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.ctx.programd.mcp_stop(slug, None), 10)

    async def stop_all(self) -> None:
        """Kill switch: every program's calls, sessions and command servers. The programs are taken from
        the database, not from this process's sessions, so a server that outlived a restart of
        the control server (programd is a separate unit) is stopped too."""
        programs = {key[0] for key in self._sessions} | set(self._calls) | {key[0] for key in self._discovering}
        slugs = {}
        with contextlib.suppress(Exception):
            slugs = {row["id"]: row["slug"] for row in self.ctx.db.q("SELECT id, slug FROM programs")}
        programs |= {program_id for program_id in slugs if self._has_stdio(program_id)}
        await asyncio.gather(*(self.stop_program(program_id, slugs.get(program_id)) for program_id in programs if program_id),
                             return_exceptions=True)

    # Delays (seconds) of the attempts to stop a command server a program lost (revoke_unshared).
    REVOKE_STOP_DELAYS: tuple[float, ...] = (0, 5, 30, 120)

    def revoke_unshared(self, resource_id: int | None = None, lost: Iterable[int] = ()) -> None:
        """After an audience change: end the sessions (and command server processes) and pending
        discoveries a program holds for shared servers no longer shared with it.

        ``resource_id`` + ``lost`` (the programs that just lost that shared resource): when it is a
        command server, its process (programd id ``r<rid>``) is also stopped directly under each of
        those programs, whether or not this process holds a session for it. A server started before
        an unclean restart of the control server is unknown to ``_sessions`` but still runs as
        the program's user with the shared server's env; and a session close swallows a failed stop.
        Each stop is retried (REVOKE_STOP_DELAYS); a stop that never succeeds is audited
        ``mcp.revoke_failed``."""
        rows = {r["id"]: r for r in self.ctx.db.q("SELECT * FROM resources WHERE kind='mcp' AND program_id=0")}
        rules = audience.restricted(self.ctx.db, audience.RESOURCE)

        def gone(key: tuple[int, int]) -> bool:
            program_id, rid = key
            return bool(program_id) and rid in rows and not audience.visible(rules, rid, program_id)

        for key in [k for k in self._sessions if gone(k)]:
            self._drop_session(key, self._sessions[key])
        for key, task in list(self._discovering.items()):
            if gone(key):
                task.cancel()
        row = rows.get(resource_id) if resource_id is not None else None
        if row is None or load_config(row).get("transport") != "stdio":
            return
        for program_id in sorted({int(b) for b in lost if b}):
            if not gone((program_id, int(resource_id))):
                continue
            program = self.ctx.db.one("SELECT slug FROM programs WHERE id=?", (program_id,))
            if program is not None:
                self._spawn(self._stop_revoked(program["slug"], "r%d" % int(resource_id), int(resource_id), program_id))

    async def _stop_revoked(self, slug: str, sid: str, resource_id: int, program_id: int) -> bool:
        error = ""
        for delay in self.REVOKE_STOP_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            if self._closing:
                return False
            if audience.allows(self.ctx.db, audience.RESOURCE, resource_id, program_id):
                return True             # shared with it again meanwhile: leave it alone
            try:
                await asyncio.wait_for(self.ctx.programd.mcp_stop(slug, sid), 10)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:    # ProgramdError, timeout: try again
                error = _one_line(str(exc) or type(exc).__name__, 300)
        log.warning("could not stop MCP server %s of %s after it was unshared: %s", sid, slug, error)
        with contextlib.suppress(Exception):
            self.ctx.audit.log("system", "mcp.revoke_failed", {"slug": slug, "resource_id": resource_id,
                                                                "error": error})
        return False

    def forget_resource(self, resource_id: int) -> None:
        """The resource was removed or reconfigured: end its sessions (all programs)."""
        for key in [k for k in self._sessions if k[1] == resource_id]:
            self._drop_session(key, self._sessions[key])
        for key, task in list(self._discovering.items()):
            if key[1] == resource_id:
                task.cancel()

    async def close(self) -> None:
        self._closing = True
        for tasks in list(self._calls.values()):
            for task in list(tasks):
                task.cancel()
        sessions, self._sessions = list(self._sessions.values()), {}
        await asyncio.gather(*(self._close_session(s) for s in sessions), return_exceptions=True)
        for task in list(self._bg):
            task.cancel()
        if self._bg:
            await asyncio.gather(*list(self._bg), return_exceptions=True)
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
        self._http_session = None
