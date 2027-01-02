"""Shared fakes for the runtime tests (no test cases in this module).

* ``FakeDB``     in-memory sqlite with the SPEC 4.5 schema and the Database q/one/x/tx API
* ``make_ctx``   a Ctx stand-in: db, events, brain, programd, programs, audit
* ``StubLLM``    a scriptable OpenAI-compatible server on 127.0.0.1 (SSE or plain JSON)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import sys
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _sub in ("common", "server"):
    _path = os.path.join(_ROOT, _sub)
    if _path not in sys.path:
        sys.path.insert(0, _path)

from aiohttp import web  # noqa: E402

SCHEMA = """
CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE sessions(token_hash TEXT PRIMARY KEY, created_at TEXT, expires_at TEXT);
CREATE TABLE providers(id INTEGER PRIMARY KEY, name TEXT, base_url TEXT, api_key TEXT, model TEXT, headers TEXT,
          verify_tls INTEGER, vision INTEGER, context_tokens INTEGER, max_output_tokens INTEGER,
          temperature REAL, extra_body TEXT, is_default INTEGER, protocol TEXT DEFAULT 'openai');
CREATE TABLE programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, role TEXT, color TEXT, provider_id INTEGER,
     model TEXT, approval_mode TEXT, allowed_tools TEXT, allow_sudo INTEGER, allow_internet INTEGER,
     max_steps INTEGER, display INTEGER UNIQUE, paused INTEGER, created_at TEXT, last_activity_at TEXT);
CREATE TABLE messages(id INTEGER PRIMARY KEY, program_id INTEGER, run_id INTEGER, role TEXT, kind TEXT, content TEXT,
         reasoning TEXT, tool TEXT, source TEXT, image BLOB, created_at TEXT);
CREATE TABLE message_images(id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER, program_id INTEGER, position INTEGER, mime TEXT,
         name TEXT, path TEXT, size INTEGER, width INTEGER, height INTEGER, data BLOB, created_at TEXT);
CREATE TABLE history(id INTEGER PRIMARY KEY, program_id INTEGER, run_id INTEGER, msg TEXT, created_at TEXT);
CREATE TABLE runs(id INTEGER PRIMARY KEY, program_id INTEGER, source TEXT, status TEXT, steps INTEGER, started_at TEXT,
     ended_at TEXT, error TEXT, prompt_tokens INTEGER, completion_tokens INTEGER);
CREATE TABLE approvals(id INTEGER PRIMARY KEY, program_id INTEGER, message_id INTEGER, tool TEXT, args TEXT, status TEXT, created_at TEXT);
CREATE TABLE brain_meta(program_id INTEGER, name TEXT, mode TEXT, enabled INTEGER, PRIMARY KEY(program_id, name));
CREATE TABLE resources(id INTEGER PRIMARY KEY, program_id INTEGER, name TEXT, kind TEXT, location TEXT, notes TEXT, env TEXT);
CREATE TABLE routines(id INTEGER PRIMARY KEY, program_id INTEGER, name TEXT, schedule TEXT, prompt TEXT, enabled INTEGER,
         last_run_at TEXT, next_run_at TEXT, last_status TEXT);
CREATE TABLE audit(id INTEGER PRIMARY KEY, at TEXT, actor TEXT, action TEXT, detail TEXT);
CREATE TABLE shared_audience(kind TEXT, ref TEXT, program_ids TEXT, PRIMARY KEY(kind, ref));
"""


class FakeDB:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._depth = 0

    def q(self, sql, params=()):
        return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def one(self, sql, params=()):
        row = self.conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row is not None else None

    def x(self, sql, params=()):
        cur = self.conn.execute(sql, tuple(params))
        if sql.lstrip()[:7].upper().startswith(("INSERT", "REPLACE")):
            return int(cur.lastrowid or 0)
        return int(cur.rowcount)

    @contextlib.contextmanager
    def tx(self):
        outer = self._depth == 0
        if outer:
            self.conn.execute("BEGIN")
        self._depth += 1
        try:
            yield self
        except BaseException:
            self._depth -= 1
            if outer:
                self.conn.execute("ROLLBACK")
            raise
        else:
            self._depth -= 1
            if outer:
                self.conn.execute("COMMIT")


class FakeEvents:
    def __init__(self) -> None:
        self.log: list[tuple[str, dict]] = []

    def publish(self, event_type, data=None):
        self.log.append((event_type, json.loads(json.dumps(data or {}))))

    def of(self, event_type):
        return [data for kind, data in self.log if kind == event_type]


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[tuple[str, str, object]] = []

    def log(self, actor, action, detail=""):
        self.entries.append((actor, action, detail))

    def actions(self):
        return [action for _, action, _ in self.entries]


class FakeBrain:
    """Same surface as the foundation BrainStore: list / list_shared / read / read_shared / write."""

    def __init__(self) -> None:
        self.program: dict[int, dict[str, dict]] = {}
        self.shared: dict[str, dict] = {}

    def put(self, program_id, name, content, mode="reference", enabled=True):
        target = self.shared if program_id in (None, 0) else self.program.setdefault(program_id, {})
        target[name] = {"content": content, "mode": mode, "enabled": enabled}

    @staticmethod
    def _describe(name, entry, scope):
        return {"name": name, "size": len(entry["content"]), "mode": entry["mode"], "enabled": entry["enabled"],
                "scope": scope, "updated_at": "2026-01-01T00:00:00Z", "writable_by_program": name == "MEMORY.md"}

    def list(self, program_id=None):
        return [self._describe(n, e, "program") for n, e in sorted(self.program.get(program_id, {}).items())]

    def list_shared(self):
        return [self._describe(n, e, "shared") for n, e in sorted(self.shared.items())]

    def read(self, program_id, name):
        try:
            return self.program[program_id][name]["content"]
        except KeyError:
            raise ValueError("no such brain file: %s" % name) from None

    def read_shared(self, name):
        try:
            return self.shared[name]["content"]
        except KeyError:
            raise ValueError("no such brain file: %s" % name) from None

    def write(self, program_id, name, content, by_program=False):
        files = self.program.setdefault(program_id, {})
        entry = files.setdefault(name, {"content": "", "mode": "always" if name == "MEMORY.md" else "reference",
                                        "enabled": True})
        entry["content"] = content
        return self._describe(name, entry, "program")


class FakeProgramd:
    """Scriptable programd. ``handlers[name]`` may be a dict result, or a (possibly async) callable
    ``(slug, call_id, args) -> result``. Unscripted tools succeed with a descriptive text."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, dict, float]] = []
        self.cancelled: list[tuple[str, str]] = []
        self.handlers: dict[str, object] = {}
        self.started = asyncio.Event()

    async def call_tool(self, slug, call_id, name, args=None, timeout=None):
        self.calls.append((slug, call_id, name, dict(args or {}), timeout))
        self.started.set()
        handler = self.handlers.get(name)
        if handler is None:
            return {"ok": True, "text": "%s ok %s" % (name, json.dumps(args or {}, sort_keys=True)), "images": [], "meta": {}}
        if callable(handler):
            out = handler(slug, call_id, dict(args or {}))
            if asyncio.iscoroutine(out):
                out = await out
            return out
        return handler

    async def cancel(self, slug, call_id):
        self.cancelled.append((slug, call_id))
        return True

    def names(self):
        return [name for _, _, name, _, _ in self.calls]


class FakePrograms:
    """Records the live status at every publish, like program.updated events would carry it."""

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.published: list[tuple[int, dict]] = []

    def get(self, program_id):
        row = self.ctx.db.one("SELECT * FROM programs WHERE id=?", (program_id,))
        return dict(row, **self.ctx.runtime.status(program_id)) if row else None

    def publish(self, program_id):
        self.published.append((program_id, dict(self.ctx.runtime.status(program_id))))

    def statuses(self, program_id):
        return [status["status"] for bid, status in self.published if bid == program_id]


def make_ctx():
    ctx = types.SimpleNamespace()
    ctx.db = FakeDB()
    ctx.events = FakeEvents()
    ctx.brain = FakeBrain()
    ctx.programd = FakeProgramd()
    ctx.audit = FakeAudit()
    ctx.programs = FakePrograms(ctx)
    ctx.gridctl = None
    ctx.data_dir = None
    ctx.runtime = None
    return ctx


def add_provider(db, base_url, **over):
    row = {"name": "stub", "base_url": base_url, "api_key": "sk-test", "model": "stub-model", "headers": "{}",
           "verify_tls": 1, "vision": 0, "context_tokens": 64000, "max_output_tokens": 4096, "temperature": None,
           "extra_body": "{}", "is_default": 1}
    row.update(over)
    for key in ("headers", "extra_body"):
        if not isinstance(row[key], str):
            row[key] = json.dumps(row[key])
    cols = ", ".join(row)
    return db.x("INSERT INTO providers(%s) VALUES(%s)" % (cols, ", ".join("?" for _ in row)), tuple(row.values()))


def add_program(db, slug="scout", **over):
    row = {"slug": slug, "name": slug.capitalize(), "role": "Tester", "color": "cyan", "provider_id": None,
           "model": None, "approval_mode": "auto", "allowed_tools": "[]", "allow_sudo": 0, "allow_internet": 1,
           "max_steps": 80, "display": 10 + len(db.q("SELECT id FROM programs")), "paused": 0,
           "created_at": "2026-01-01T00:00:00Z", "last_activity_at": None}
    row.update(over)
    if not isinstance(row["allowed_tools"], str):
        row["allowed_tools"] = json.dumps(row["allowed_tools"])
    cols = ", ".join(row)
    return db.x("INSERT INTO programs(%s) VALUES(%s)" % (cols, ", ".join("?" for _ in row)), tuple(row.values()))


# ---------------------------------------------------------------------------------------------
# stub LLM
# ---------------------------------------------------------------------------------------------

def tool_call(name, args, call_id=None):
    return {"id": call_id or "call_%s" % name, "name": name,
            "arguments": args if isinstance(args, str) else json.dumps(args)}


def sse_events(spec: dict) -> list[bytes]:
    """Encode a reply spec as SSE frames the way real providers do."""
    def frame(delta=None, finish=None, usage=None, choices=True):
        obj = {"id": "chatcmpl-stub", "object": "chat.completion.chunk", "model": "stub-model"}
        obj["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish}] if choices else []
        if usage:
            obj["usage"] = usage
        return ("data: " + json.dumps(obj) + "\n\n").encode()

    piece = int(spec.get("piece", 6))
    out = [b": keep-alive\n\n", frame({"role": "assistant", "content": ""})]
    reasoning_key = spec.get("reasoning_key", "reasoning_content")
    reasoning = spec.get("reasoning") or ""
    for i in range(0, len(reasoning), piece):
        out.append(frame({reasoning_key: reasoning[i:i + piece]}))
    content = spec.get("content") or ""
    for i in range(0, len(content), piece):
        out.append(frame({"content": content[i:i + piece]}))
        if i == 0:
            out.append(b": ping\r\n\r\n")
    calls = spec.get("tool_calls") or []
    for index, call in enumerate(calls):
        args = call["arguments"]
        if spec.get("args_one_chunk"):
            out.append(frame({"tool_calls": [{"index": index, "id": call["id"], "type": "function",
                                              "function": {"name": call["name"], "arguments": args}}]}))
            continue
        out.append(frame({"tool_calls": [{"index": index, "id": call["id"], "type": "function",
                                          "function": {"name": call["name"], "arguments": ""}}]}))
        for i in range(0, len(args), piece):
            out.append(frame({"tool_calls": [{"index": index, "function": {"arguments": args[i:i + piece]}}]}))
    out.append(frame({}, finish=spec.get("finish") or ("tool_calls" if calls else "stop")))
    if not spec.get("no_usage"):
        out.append(frame(usage=spec.get("usage") or {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
                         choices=False))
    if not spec.get("no_done"):
        out.append(b"data: [DONE]\n\n")
    return out


def json_reply(spec: dict) -> dict:
    message = {"role": "assistant", "content": spec.get("content") or ""}
    if spec.get("reasoning"):
        message[spec.get("reasoning_key", "reasoning_content")] = spec["reasoning"]
    calls = spec.get("tool_calls") or []
    if calls:
        message["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]
    return {"id": "chatcmpl-stub", "object": "chat.completion", "model": "stub-model",
            "choices": [{"index": 0, "message": message, "finish_reason": spec.get("finish") or ("tool_calls" if calls else "stop")}],
            "usage": spec.get("usage") or {"prompt_tokens": 11, "completion_tokens": 7}}


class StubLLM:
    """Scripted OpenAI-compatible endpoint.

    ``script`` is a list consumed one entry per chat request; an entry is a reply spec dict or a
    callable ``(body) -> spec``. When the script is empty, ``default`` is used (a plain "done").

    Spec keys: content, reasoning, reasoning_key, tool_calls, usage, no_usage, no_done, piece,
    args_one_chunk, finish (finish_reason, e.g. "length"), mode ("sse" | "json"), status + error (HTTP error), headers (response),
    slice (write the SSE byte stream in N-byte slices), hold (asyncio.Event awaited mid-stream),
    stall (seconds to sleep mid-stream), raw (bytes sent verbatim as the SSE body),
    content_type.
    """

    def __init__(self) -> None:
        self.script: list = []
        self.default = {"content": "done"}
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.models = ["stub-model", "alpha"]
        self.model_requests = 0
        self.base_url = ""
        self._runner = None

    async def start(self) -> "StubLLM":
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self._chat)
        app.router.add_get("/v1/models", self._models)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = "http://127.0.0.1:%d/v1" % port
        return self

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _models(self, request):
        self.model_requests += 1
        return web.json_response({"object": "list", "data": [{"id": m, "object": "model"} for m in self.models]})

    async def _chat(self, request):
        body = await request.json()
        self.requests.append(body)
        self.headers.append(dict(request.headers))
        entry = self.script.pop(0) if self.script else self.default
        spec = entry(body) if callable(entry) else entry
        if spec.get("status"):
            return web.json_response({"error": {"message": spec.get("error", "boom"), "type": "stub"}},
                                     status=spec["status"], headers=spec.get("headers") or {})
        if spec.get("mode") == "json" or (spec.get("mode") is None and not body.get("stream")):
            return web.json_response(json_reply(spec))
        response = web.StreamResponse(headers={"Content-Type": spec.get("content_type", "text/event-stream")})
        await response.prepare(request)
        frames = [spec["raw"]] if spec.get("raw") is not None else sse_events(spec)
        half = max(1, len(frames) // 2)
        try:
            for number, data in enumerate(frames):
                if number == half:
                    if spec.get("hold") is not None:
                        await spec["hold"].wait()
                    if spec.get("stall"):
                        await asyncio.sleep(spec["stall"])
                size = spec.get("slice")
                if size:
                    for i in range(0, len(data), size):
                        await response.write(data[i:i + size])
                        await asyncio.sleep(0)
                else:
                    await response.write(data)
            await response.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return response


async def wait_until(predicate, timeout=5.0, interval=0.01):
    """Poll until ``predicate()`` is truthy; raises AssertionError on timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if loop.time() > deadline:
            raise AssertionError("condition not reached within %.1fs" % timeout)
        await asyncio.sleep(interval)


def history(db, program_id):
    return [json.loads(r["msg"]) for r in db.q("SELECT msg FROM history WHERE program_id=? ORDER BY id", (program_id,))]


def timeline(db, program_id):
    rows = db.q("SELECT id, role, kind, content, reasoning, tool, source, run_id, image FROM messages "
                "WHERE program_id=? ORDER BY id", (program_id,))
    for row in rows:
        row["tool"] = json.loads(row["tool"]) if row["tool"] else None
    return rows


def assert_valid_transcript(messages):
    """Every assistant tool_calls message is followed by exactly its tool results."""
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg["role"] == "tool":
            raise AssertionError("orphan tool message at %d" % i)
        if msg["role"] == "assistant" and msg.get("tool_calls"):
            ids = [c["id"] for c in msg["tool_calls"]]
            got = [m.get("tool_call_id") for m in messages[i + 1:i + 1 + len(ids)]
                   if m["role"] == "tool"]
            if got != ids:
                raise AssertionError("tool results %r do not match calls %r at %d" % (got, ids, i))
            i += 1 + len(ids)
            continue
        i += 1
