#!/usr/bin/env python3
"""End-to-end smoke test for a running CYBERTRON control server.

    python3 scripts/e2e_smoke.py --base http://host:7717 \
        [--password X [--setup-token TOKEN]] [--llm http://host:8099/v1] [--keep] [--lenient]

It drives the public HTTP API only (SPEC 4.3 / 4.4):

  1. asks ``/api/auth`` how the server is protected. ``"auth":"none"`` (the default: no login)
     needs nothing. ``"auth":"password"``: first-run setup (when --setup-token is given and
     still needed), then login with --password
  2. creates a provider pointing at the LLM (scripts/mock_llm.py by default) and tests it
  3. creates a program and waits for its desktop to be ``running``
  4. sends one message full of mock directives (shell_exec, file_write + file_read,
     browser_navigate, desktop_screenshot), follows ``/api/events`` and checks that every
     tool card reaches ``ok`` and that the final assistant message arrives
  5. uploads a brain file and checks it is listed and readable
  6. takes control of the desktop and hands it back
  7. deletes the program and the provider (skipped with --keep)

Every step prints PASS or FAIL; the exit status is 0 only when nothing failed.

``--llm`` is resolved by the *server*, so ``127.0.0.1`` there means the machine CYBERTRON
runs on. ``--lenient`` downgrades checks on the *content* of tool results (and the desktop
thumbnail) to warnings, for servers started with CYBERTRON_FAKE=1 whose fake tools do not
really run anything.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
import time
from typing import Any, Awaitable, Callable

import aiohttp

CSRF_HEADERS = {"X-Cybertron": "1"}
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8"
PAGE_MARKER = "CYBERTRON SMOKE PAGE"
DEFAULT_PAGE = "data:text/html,<title>cybertron-smoke</title><h1>%s</h1>" % PAGE_MARKER.replace(" ", "%20")


class Fail(Exception):
    """A step did not hold."""


class Warn(Exception):
    """A check that is only advisory in --lenient mode did not hold."""


class Abort(Exception):
    """A step the rest of the run depends on failed."""


def clip(value: Any, limit: int = 240) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


def unwrap(obj: Any, key: str) -> dict:
    """Accept both ``{...object...}`` and ``{"<key>": {...object...}}`` response bodies."""
    if isinstance(obj, dict) and isinstance(obj.get(key), dict):
        return obj[key]
    if isinstance(obj, dict):
        return obj
    raise Fail("expected a JSON object, got %s" % clip(obj))


# --------------------------------------------------------------------------- SSE follower

class EventFollower:
    """Keeps ``/api/events`` open and folds what arrives into a view of one program's timeline."""

    def __init__(self, session: aiohttp.ClientSession, base: str, headers: dict | None = None):
        self.session = session
        self.base = base
        self.headers = headers if headers is not None else {}
        self.program_id: int | None = None
        self.connected = asyncio.Event()
        self.error: str = ""
        self.counts: dict[str, int] = {}
        self.messages: dict[int, dict] = {}
        self.deltas: dict[int, int] = {}
        self.program: dict | None = None
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._run())

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=90)
        try:
            async with self.session.get(self.base + "/api/events", timeout=timeout,
                                        headers={**self.headers, "Accept": "text/event-stream"}) as resp:
                if resp.status != 200:
                    self.error = "GET /api/events -> HTTP %d" % resp.status
                    return
                self.connected.set()
                event, data = "message", []
                async for raw in resp.content:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line == "":
                        if data:
                            self._dispatch(event, "\n".join(data))
                        event, data = "message", []
                    elif line.startswith(":"):
                        continue
                    elif line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].lstrip(" "))
                self.error = "the /api/events stream ended"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = "the /api/events stream broke: %s" % (exc or type(exc).__name__)
        finally:
            self.connected.set()

    def _dispatch(self, event: str, payload: str) -> None:
        self.counts[event] = self.counts.get(event, 0) + 1
        try:
            data = json.loads(payload)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        if event in ("message.created", "message.updated"):
            msg = data.get("message")
            if isinstance(msg, dict) and msg.get("program_id") == self.program_id and "id" in msg:
                self.messages[msg["id"]] = msg
        elif event == "message.delta":
            if data.get("program_id") == self.program_id:
                mid = data.get("message_id")
                self.deltas[mid] = self.deltas.get(mid, 0) + 1
        elif event == "program.updated":
            program = data.get("program")
            if isinstance(program, dict) and program.get("id") == self.program_id:
                self.program = program

    def timeline(self) -> list[dict]:
        return [self.messages[k] for k in sorted(self.messages)]

    def tool_cards(self, name: str) -> list[dict]:
        return [m for m in self.timeline()
                if m.get("kind") == "tool_call" and isinstance(m.get("tool"), dict)
                and m["tool"].get("name") == name]


# --------------------------------------------------------------------------- the smoke run

class Smoke:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.base = args.base.rstrip("/")
        self.results: list[tuple[str, str, str]] = []
        self.session: aiohttp.ClientSession | None = None
        self.auth_headers: dict[str, str] = {}
        self.events: EventFollower | None = None
        self.nonce = secrets.token_hex(4)
        self.provider_id: int | None = None
        self.program: dict | None = None
        self.done_marker = "SMOKE-DONE-" + self.nonce
        self.file_marker = "grid-file-" + self.nonce
        self.shell_marker = "grid-shell-" + self.nonce

    # ---- reporting

    def record(self, status: str, name: str, detail: str = "") -> None:
        self.results.append((status, name, detail))
        line = "[%s] %s" % (status, name)
        if detail:
            line += " - " + detail
        print(line, flush=True)

    async def step(self, name: str, fn: Callable[[], Awaitable[Any]],
                   critical: bool = False) -> bool:
        try:
            detail = await fn()
        except Warn as exc:
            self.record("WARN", name, str(exc))
            return True
        except Fail as exc:
            self.record("FAIL", name, str(exc))
        except asyncio.TimeoutError:
            self.record("FAIL", name, "timed out talking to the server")
        except aiohttp.ClientError as exc:
            self.record("FAIL", name, "connection problem: %s" % (exc or type(exc).__name__))
        else:
            self.record("PASS", name, detail if isinstance(detail, str) else "")
            return True
        if critical:
            raise Abort(name)
        return False

    def soft(self, message: str) -> Exception:
        """A content check failure: fatal normally, a warning with --lenient."""
        return Warn(message) if self.args.lenient else Fail(message)

    # ---- HTTP

    async def api(self, method: str, path: str, body: Any = None, raw: bytes | None = None,
                  ok: tuple = (200, 201, 204), binary: bool = False) -> Any:
        assert self.session is not None
        kwargs: dict[str, Any] = {"headers": {**CSRF_HEADERS, **self.auth_headers}}
        if raw is not None:
            kwargs["data"] = raw
        elif body is not None:
            kwargs["json"] = body
        async with self.session.request(method, self.base + path, **kwargs) as resp:
            payload = await resp.read()
            if resp.status not in ok:
                message = payload.decode("utf-8", "replace")
                try:
                    parsed = json.loads(message)
                    if isinstance(parsed, dict) and "error" in parsed:
                        message = str(parsed["error"])
                except ValueError:
                    pass
                raise Fail("%s %s -> HTTP %d: %s" % (method, path, resp.status, clip(message)))
            if binary:
                return payload
            if not payload:
                return {}
            try:
                parsed = json.loads(payload)
            except ValueError:
                parsed = None
            if parsed is not None:
                if isinstance(parsed, dict) and isinstance(parsed.get("session_key"), str):
                    # The session is bound to this key (SPEC 4.1): it goes into every later
                    # request as X-Cybertron-Key, the way the web UI does it.
                    self.auth_headers["X-Cybertron-Key"] = parsed["session_key"]
                return parsed
            if True:
                raise Fail("%s %s returned non-JSON: %s"
                           % (method, path, clip(payload.decode("utf-8", "replace"))))

    # ---- steps

    async def s_reach(self) -> str:
        auth = await self.api("GET", "/api/auth")
        if not isinstance(auth, dict) or "setup_required" not in auth:
            raise Fail("unexpected /api/auth body: %s" % clip(auth))
        self.auth = auth
        # Servers from before CYBERTRON_AUTH have no "auth" field: they always had a login.
        self.auth_mode = auth.get("auth") if auth.get("auth") in ("none", "password") else "password"
        return "auth=%s setup_required=%s" % (self.auth_mode, str(bool(auth["setup_required"])).lower())

    async def s_setup(self) -> str:
        if not self.auth.get("setup_required"):
            return "already set up, token not needed"
        if not self.args.password:
            raise Fail("first-run setup chooses the admin password; pass --password with --setup-token")
        await self.api("POST", "/api/setup",
                       {"token": self.args.setup_token.strip(), "password": self.args.password,
                        "session_key": True})
        return "admin password set"

    async def s_login(self) -> str:
        if self.auth.get("setup_required") and not self.args.setup_token:
            raise Fail("the server still needs first-run setup; pass --setup-token "
                       "(content of /etc/cybertron/setup-token)")
        if not self.args.password:
            raise Fail("this server has a login (CYBERTRON_AUTH=password); pass --password")
        reply = await self.api("POST", "/api/login", {"password": self.args.password, "session_key": True})
        if not reply.get("session_key"):
            self.auth_headers.pop("X-Cybertron-Key", None)       # an older server: cookie-only session
        auth = await self.api("GET", "/api/auth")
        if not auth.get("authenticated"):
            raise Fail("login returned success but /api/auth says authenticated=false "
                       "(session cookie not accepted?)")
        return await self.s_state()

    async def s_open(self) -> str:
        """No login: the API must simply answer, with no cookie and no key."""
        if not self.auth.get("authenticated"):
            raise Fail("/api/auth says auth=none but authenticated=false")
        if len(self.session.cookie_jar):
            raise Fail("the server set a cookie although there is no login")
        return await self.s_state()

    async def s_state(self) -> str:
        state = await self.api("GET", "/api/state")
        for key in ("programs", "providers", "kill"):
            if key not in state:
                raise Fail("/api/state has no %r" % key)
        if state.get("kill"):
            raise Fail("the kill switch is ON; turn it off before running the smoke test")
        return "version %s on %s" % (state.get("version", "?"), state.get("hostname", "?"))

    async def s_events(self) -> str:
        assert self.session is not None
        self.events = EventFollower(self.session, self.base, self.auth_headers)
        self.events.start()
        await asyncio.wait_for(self.events.connected.wait(), 20)
        if self.events.error:
            raise Fail(self.events.error)
        return "stream open"

    async def s_provider(self) -> str:
        created = await self.api("POST", "/api/providers", {
            "name": "smoke-llm-" + self.nonce, "base_url": self.args.llm.rstrip("/"),
            "model": self.args.model, "api_key": self.args.llm_key, "headers": {},
            "verify_tls": True, "vision": False, "context_tokens": 64000,
            "max_output_tokens": 4096, "temperature": None, "extra_body": {},
            "is_default": False})
        provider = unwrap(created, "provider")
        if not isinstance(provider.get("id"), int):
            raise Fail("no provider id in the response: %s" % clip(created))
        self.provider_id = provider["id"]
        if "api_key" in provider and provider["api_key"]:
            raise Fail("the provider response leaks api_key")
        return "id %d -> %s" % (self.provider_id, self.args.llm)

    async def s_provider_test(self) -> str:
        result = await self.api("POST", "/api/providers/%d/test" % self.provider_id, {})
        if not result.get("ok"):
            raise Fail("provider test failed: %s (is the LLM reachable from the server at %s?)"
                       % (clip(result.get("detail", "")), self.args.llm))
        models = await self.api("GET", "/api/providers/%d/models" % self.provider_id)
        return "%s ms, tools_ok=%s, models=%s" % (
            result.get("latency_ms", "?"), str(bool(result.get("tools_ok"))).lower(),
            clip(models.get("models", []), 80))

    async def s_program(self) -> str:
        created = await self.api("POST", "/api/programs", {
            "name": "Smoke " + self.nonce, "role": "End-to-end smoke test", "color": "orange",
            "provider_id": self.provider_id, "model": None, "approval_mode": "auto"})
        program = unwrap(created, "program")
        if not isinstance(program.get("id"), int) or not program.get("slug"):
            raise Fail("no program id/slug in the response: %s" % clip(created))
        self.program = program
        if self.events is not None:
            self.events.program_id = program["id"]
        return "id %d, slug %s, display :%s" % (program["id"], program["slug"], program.get("display"))

    async def get_program(self) -> dict:
        return unwrap(await self.api("GET", "/api/programs/%d" % self.program["id"]), "program")

    async def s_desktop(self) -> str:
        started = time.monotonic()
        deadline = started + self.args.desktop_timeout
        state, detail = "?", ""
        while True:
            program = await self.get_program()
            state, detail = program.get("desktop", "?"), program.get("status_detail", "")
            if state == "running":
                return "running after %.1f s" % (time.monotonic() - started)
            if time.monotonic() > deadline:
                raise Fail("desktop is %r after %d s (%s)"
                           % (state, self.args.desktop_timeout, clip(detail) or "no detail"))
            await asyncio.sleep(1.0)

    def script(self) -> str:
        home_file = "/home/program-%s/smoke-%s.txt" % (self.program["slug"], self.nonce)
        lines = [
            "!tool shell_exec " + json.dumps({"command": "echo " + self.shell_marker}),
            "!tool file_write " + json.dumps({"path": home_file, "content": self.file_marker + "\n"}),
            "!tool file_read " + json.dumps({"path": home_file}),
            "!tool browser_navigate " + json.dumps({"url": self.args.url}),
            "!tool desktop_screenshot {}",
            "!say " + self.done_marker,
        ]
        return "\n".join(lines)

    async def s_send(self) -> str:
        sent = await self.api("POST", "/api/programs/%d/messages" % self.program["id"],
                              {"text": self.script()})
        message = unwrap(sent, "message")
        if message.get("role") != "user" or not isinstance(message.get("id"), int):
            raise Fail("unexpected response: %s" % clip(sent))
        self.user_message_id = message["id"]
        return "message %d accepted" % message["id"]

    def _final_message(self, timeline: list[dict]) -> dict | None:
        for msg in timeline:
            if (msg.get("role") == "assistant" and msg.get("kind") == "text"
                    and not msg.get("streaming") and self.done_marker in (msg.get("content") or "")):
                return msg
        return None

    async def rest_timeline(self) -> list[dict]:
        data = await self.api("GET", "/api/programs/%d/messages?limit=100" % self.program["id"])
        return [m for m in data.get("messages", []) if isinstance(m, dict)]

    async def s_final(self) -> str:
        assert self.events is not None
        started = time.monotonic()
        deadline = started + self.args.timeout
        while True:
            final = self._final_message(self.events.timeline())
            if final is not None:
                return "message %d after %.1f s (%d delta events)" % (
                    final["id"], time.monotonic() - started,
                    self.events.deltas.get(final["id"], 0))
            errors = [m for m in self.events.timeline() if m.get("kind") == "error"]
            stream_dead = bool(self.events.error)
            if errors or stream_dead or time.monotonic() > deadline:
                rest = await self.rest_timeline()
                rest_errors = [m for m in rest if m.get("kind") == "error"]
                if errors or rest_errors:
                    raise Fail("the run reported an error: %s"
                               % clip((errors or rest_errors)[-1].get("content", "")))
                if self._final_message(rest) is not None:
                    raise Fail("the final message exists in GET /messages but never arrived "
                               "over /api/events (%s)"
                               % (self.events.error or "events seen: %s" % clip(self.events.counts)))
                if stream_dead:
                    raise Fail(self.events.error)
                last = rest[-1] if rest else {}
                raise Fail("no final assistant message within %d s; last timeline entry: %s"
                           % (self.args.timeout, clip({k: last.get(k) for k in
                                                       ("id", "role", "kind", "content", "tool")})))
            await asyncio.sleep(0.2)

    def _card(self, name: str) -> dict:
        assert self.events is not None
        cards = self.events.tool_cards(name)
        if not cards:
            raise Fail("no tool card for %s arrived over /api/events" % name)
        card = cards[-1]
        tool = card["tool"]
        if tool.get("status") != "ok":
            raise Fail("status is %r, result: %s"
                       % (tool.get("status"), clip(tool.get("result", ""))))
        return card

    def tool_step(self, name: str, expect: str = "") -> Callable[[], Awaitable[str]]:
        async def check() -> str:
            card = self._card(name)
            result = card["tool"].get("result") or ""
            if expect and expect not in result:
                raise self.soft("status ok but the result does not contain %r: %s"
                                % (expect, clip(result)))
            return "ok: " + clip(result, 100)
        return check

    async def s_screenshot_card(self) -> str:
        card = self._card("desktop_screenshot")
        if not card["tool"].get("has_image"):
            raise self.soft("status ok but has_image is false")
        try:
            image = await self.api(
                "GET", "/api/programs/%d/messages/%d/image" % (self.program["id"], card["id"]),
                binary=True)
        except Fail as exc:
            raise self.soft(str(exc))
        if not image.startswith(PNG_MAGIC):
            raise self.soft("the stored screenshot is not a PNG (%d bytes)" % len(image))
        return "ok, PNG %d bytes" % len(image)

    async def s_history(self) -> str:
        rest = await self.rest_timeline()
        ids = [m.get("id") for m in rest]
        if ids != sorted(ids):
            raise Fail("GET /messages is not in ascending id order")
        if self.user_message_id not in ids:
            raise Fail("the user message is missing from GET /messages")
        if self._final_message(rest) is None:
            raise Fail("the final assistant message is missing from GET /messages")
        cards = [m for m in rest if m.get("kind") == "tool_call"]
        if len(cards) < 5:
            raise Fail("expected 5 tool cards in GET /messages, found %d" % len(cards))
        deadline = time.monotonic() + 15
        while True:
            program = await self.get_program()
            if program.get("status") == "idle":
                return "%d entries, program idle" % len(rest)
            if time.monotonic() > deadline:
                raise Fail("program status is %r after the run, expected idle" % program.get("status"))
            await asyncio.sleep(0.5)

    async def s_thumbnail(self) -> str:
        try:
            image = await self.api("GET", "/api/programs/%d/screenshot" % self.program["id"], binary=True)
        except Fail as exc:
            raise self.soft(str(exc))
        if not image.startswith(JPEG_MAGIC):
            raise self.soft("thumbnail is not a JPEG (%d bytes)" % len(image))
        return "JPEG %d bytes" % len(image)

    async def s_brain(self) -> str:
        name = "SMOKE.md"
        content = "# Smoke\n\nUploaded by e2e_smoke %s.\n" % self.nonce
        path = "/api/programs/%d/brain" % self.program["id"]
        await self.api("PUT", "%s/%s" % (path, name), {"content": content, "mode": "reference"})
        listing = await self.api("GET", path)
        files = [f for f in listing.get("files", []) if isinstance(f, dict)]
        entry = next((f for f in files if f.get("name") == name
                      and f.get("scope", "program") == "program"), None)
        if entry is None:
            raise Fail("%s is not listed: %s" % (name, clip([f.get("name") for f in files])))
        if entry.get("mode") != "reference":
            raise Fail("mode is %r, expected reference" % entry.get("mode"))
        if "budget_chars" not in listing or "always_chars" not in listing:
            raise Fail("brain listing lacks always_chars/budget_chars")
        fetched = await self.api("GET", "%s/%s" % (path, name))
        if fetched.get("content") != content:
            raise Fail("content read back differs: %s" % clip(fetched.get("content", "")))
        return "%s listed (%s bytes, %d files total)" % (name, entry.get("size"), len(files))

    async def set_control(self, holder: str) -> None:
        await self.api("POST", "/api/programs/%d/control" % self.program["id"], {"holder": holder})
        deadline = time.monotonic() + 10
        while True:
            seen = (await self.get_program()).get("control")
            if seen == holder:
                return
            if time.monotonic() > deadline:
                raise Fail("control is %r after requesting %r" % (seen, holder))
            await asyncio.sleep(0.3)

    async def s_take(self) -> str:
        await self.set_control("user")
        return "control=user"

    async def s_return(self) -> str:
        await self.set_control("program")
        return "control=program"

    async def s_delete_program(self) -> str:
        program_id = self.program["id"]
        await self.api("DELETE", "/api/programs/%d" % program_id)
        deadline = time.monotonic() + 60
        while True:
            state = await self.api("GET", "/api/state")
            if all(b.get("id") != program_id for b in state.get("programs", [])):
                self.program = None
                return "program %d gone" % program_id
            if time.monotonic() > deadline:
                raise Fail("program %d is still in /api/state 60 s after DELETE" % program_id)
            await asyncio.sleep(1.0)

    async def s_delete_provider(self) -> str:
        await self.api("DELETE", "/api/providers/%d" % self.provider_id)
        gone = self.provider_id
        self.provider_id = None
        return "provider %d gone" % gone

    # ---- orchestration

    async def run(self) -> int:
        timeout = aiohttp.ClientTimeout(total=120)
        jar = aiohttp.CookieJar(unsafe=True)        # the server is usually addressed by IP
        async with aiohttp.ClientSession(cookie_jar=jar, timeout=timeout) as session:
            self.session = session
            try:
                await self.flow()
            except Abort as exc:
                print("aborting: step %r is required by everything after it" % str(exc),
                      flush=True)
            finally:
                await self.cleanup()
                if self.events is not None:
                    await self.events.close()
        return self.summary()

    async def flow(self) -> None:
        await self.step("server reachable", self.s_reach, critical=True)
        if self.auth_mode == "none":
            await self.step("no login needed", self.s_open, critical=True)
        else:
            if self.args.setup_token:
                await self.step("first-run setup", self.s_setup, critical=True)
            await self.step("login", self.s_login, critical=True)
        await self.step("event stream", self.s_events, critical=True)
        await self.step("create provider", self.s_provider, critical=True)
        await self.step("provider test", self.s_provider_test)
        await self.step("create program", self.s_program, critical=True)
        await self.step("desktop running", self.s_desktop, critical=True)
        await self.step("send message", self.s_send, critical=True)
        if await self.step("final assistant message", self.s_final):
            await self.step("tool shell_exec", self.tool_step("shell_exec", self.shell_marker))
            await self.step("tool file_write", self.tool_step("file_write"))
            await self.step("tool file_read", self.tool_step("file_read", self.file_marker))
            await self.step("tool browser_navigate", self.tool_step(
                "browser_navigate", PAGE_MARKER if self.args.url == DEFAULT_PAGE else ""))
            await self.step("tool desktop_screenshot", self.s_screenshot_card)
            await self.step("message history", self.s_history)
        await self.step("desktop thumbnail", self.s_thumbnail)
        await self.step("brain upload", self.s_brain)
        if await self.step("take control", self.s_take):
            await self.step("return control", self.s_return)

    async def cleanup(self) -> None:
        if self.args.keep:
            if self.program is not None:
                print("[KEEP] program %d (%s) and provider %s left in place"
                      % (self.program["id"], self.program["slug"], self.provider_id), flush=True)
            return
        try:
            if self.program is not None:
                await self.step("delete program", self.s_delete_program)
            if self.provider_id is not None and self.program is None:
                await self.step("delete provider", self.s_delete_provider)
        except Abort:
            pass

    def summary(self) -> int:
        passed = sum(1 for r in self.results if r[0] == "PASS")
        warned = sum(1 for r in self.results if r[0] == "WARN")
        failed = [r for r in self.results if r[0] == "FAIL"]
        print("", flush=True)
        if failed or not self.results:
            print("SMOKE FAILED: %d passed, %d warnings, %d failed (%s)"
                  % (passed, warned, len(failed), ", ".join(r[1] for r in failed)), flush=True)
            return 1
        print("SMOKE PASSED: %d passed, %d warnings" % (passed, warned), flush=True)
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="End-to-end smoke test against a running CYBERTRON server.")
    parser.add_argument("--base", required=True, help="server URL, e.g. http://192.168.64.5:7717")
    parser.add_argument("--password", default="",
                        help="admin password; only for servers with CYBERTRON_AUTH=password "
                             "(the default, auth none, has no login)")
    parser.add_argument("--setup-token", default="",
                        help="password mode: run first-run setup with this token if still needed")
    parser.add_argument("--llm", default="http://127.0.0.1:8099/v1",
                        help="OpenAI-compatible base URL as seen FROM THE SERVER "
                             "(default: mock_llm on the server's own loopback)")
    parser.add_argument("--llm-key", default="", help="API key for --llm (mock_llm needs none)")
    parser.add_argument("--model", default="mock-1")
    parser.add_argument("--url", default=DEFAULT_PAGE,
                        help="page for browser_navigate (default: a data: URL, needs no network)")
    parser.add_argument("--timeout", type=int, default=240,
                        help="seconds to wait for the scripted run to finish")
    parser.add_argument("--desktop-timeout", type=int, default=240,
                        help="seconds to wait for the new program's desktop to be running")
    parser.add_argument("--keep", action="store_true",
                        help="leave the smoke program and provider in place")
    parser.add_argument("--lenient", action="store_true",
                        help="tool-result content checks only warn (for CYBERTRON_FAKE=1 servers)")
    args = parser.parse_args(argv)
    if not args.base.startswith(("http://", "https://")):
        parser.error("--base must start with http:// or https://")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(Smoke(args).run())
    except KeyboardInterrupt:
        print("\ninterrupted", flush=True)
        return 130


if __name__ == "__main__":
    sys.exit(main())
