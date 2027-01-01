"""Server-side tools (SPEC 4.7): things the control server does for a program instead of programd.

``brain_read``, ``brain_search`` and ``memory_write`` are executed here. ``ask_user`` and
``request_human`` only have their schemas here — they suspend the run, so ``runtime.py``
implements them.

:class:`BrainAccess` is the one place that talks to ``ctx.brain`` (the foundation's
``BrainStore``); it accepts sync or async stores, string or dict return values, and either a
combined program+shared listing or separate "shared" methods. Shared files reach a program only through
``list_shared_for(program_id)`` / ``read_shared_for(program_id, name)`` when the store has them (the real
``BrainStore`` does): they apply the audience of each shared file (audience.py).
"""

from __future__ import annotations

import inspect
import logging
import re
from typing import Any, Callable

log = logging.getLogger("cybertron.tools_server")

MEMORY_FILE = "MEMORY.md"
IDENTITY_FILE = "IDENTITY.md"
MEMORY_CAP = 24000
READ_CAP = 60000
SEARCH_MAX_HITS = 24
SHARED_PROGRAM_ID = 0           # brain_meta convention: program_id 0 = shared


def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False},
        },
    }


SERVER_TOOLS: list[dict] = [
    _fn("brain_read",
        "Open one of your brain files (markdown knowledge the user gave you, or your own MEMORY.md) "
        "and return its full text. Use it for files listed under 'Reference files' in your "
        "instructions when the task touches their topic.",
        {"name": {"type": "string", "description": "File name exactly as listed, e.g. 'Deploy runbook.md'."}},
        ["name"]),
    _fn("brain_search",
        "Search all of your brain files (always-on and reference, yours and shared) for words or a "
        "phrase. Returns matching lines with file names and line numbers. Use it when you do not "
        "know which file holds something.",
        {"query": {"type": "string", "description": "Words or a phrase to look for (case-insensitive)."}},
        ["query"]),
    _fn("memory_write",
        "Save durable notes to your MEMORY.md, which is loaded into your instructions in every "
        "future conversation. Store only what will matter later: stable facts about the user and "
        "their systems, preferences, how-to steps that worked, where things live. Never store "
        "passwords, tokens or other secrets. mode 'append' adds to the end; mode 'replace' "
        "rewrites the whole file (use it to reorganise or prune). Limit: 24000 characters.",
        {"content": {"type": "string", "description": "Markdown text to store."},
         "mode": {"type": "string", "enum": ["append", "replace"], "description": "Default 'append'."}},
        ["content"]),
    _fn("ask_user",
        "Ask the user a question and wait for the answer. Use it when you are blocked on a decision "
        "or information only they have (which account, which of several options, missing "
        "requirement), or before something destructive or irreversible. The run pauses until they "
        "reply; their reply is returned as the result. Ask one clear question; do not use it for "
        "progress updates.",
        {"question": {"type": "string", "description": "The question, with the options if there are any."}},
        ["question"]),
    _fn("request_human",
        "Ask the user to take over your desktop for a step you cannot or must not do yourself: "
        "typing a password or 2FA code, solving a CAPTCHA, approving a payment, a login in their "
        "name. The run pauses; it resumes when they hand control back. Leave the screen exactly "
        "where they need to act and say precisely what to do.",
        {"reason": {"type": "string", "description": "What you need them to do on the desktop, and where."}},
        ["reason"]),
]

SERVER_TOOL_NAMES: set[str] = {tool["function"]["name"] for tool in SERVER_TOOLS}
WAITING_TOOLS: set[str] = {"ask_user", "request_human"}       # implemented by runtime.py


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _content_of(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        inner = value.get("content")
        return None if inner is None else str(inner)
    return str(value)


class BrainAccess:
    """Tolerant adapter over ``ctx.brain``."""

    def __init__(self, ctx: Any):
        self.ctx = ctx

    @property
    def store(self) -> Any:
        return getattr(self.ctx, "brain", None)

    async def _call(self, names: tuple[str, ...], *args: Any, **kwargs: Any) -> tuple[bool, Any]:
        """Call the first method of ``names`` that exists. Returns (found, result)."""
        store = self.store
        for name in names:
            method = getattr(store, name, None)
            if callable(method):
                return True, await _maybe_await(method(*args, **kwargs))
        return False, None

    async def files(self, program_id: int) -> list[dict]:
        """Every brain file visible to the program: BrainFile dicts with ``scope`` program|shared."""
        if self.store is None:
            return []
        out: list[dict] = []
        seen: set[tuple[str, str]] = set()

        def add(items: Any, default_scope: str) -> None:
            if isinstance(items, dict):
                items = items.get("files") or []
            for item in items or []:
                if isinstance(item, str):
                    item = {"name": item}
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                entry = dict(item)
                entry["scope"] = entry.get("scope") or default_scope
                entry.setdefault("mode", "always" if entry["name"] in (IDENTITY_FILE, MEMORY_FILE) else "reference")
                entry.setdefault("enabled", True)
                entry.setdefault("size", 0)
                key = (entry["scope"], entry["name"])
                if key not in seen:
                    seen.add(key)
                    out.append(entry)

        try:
            add(await _maybe_await(self.store.list(program_id)), "program")
        except Exception:
            log.exception("brain.list(%s) failed", program_id)
        if not any(entry["scope"] == "shared" for entry in out):
            try:
                found, items = await self._call(("list_shared_for",), program_id)
                if not found:
                    found, items = await self._call(("list_shared", "shared_list"))
                if found:
                    add(items, "shared")
            except Exception:
                log.exception("listing shared brain files failed")
        return out

    async def read(self, program_id: int, name: str, scope: str = "program") -> str | None:
        """File text, or None when it does not exist."""
        if self.store is None:
            return None
        try:
            if scope == "shared":
                found, value = await self._call(("read_shared_for",), program_id, name)
                if not found:
                    found, value = await self._call(("read_shared", "shared_read"), name)
                if not found:
                    value = await _maybe_await(self.store.read(SHARED_PROGRAM_ID, name))
            else:
                value = await _maybe_await(self.store.read(program_id, name))
        except (LookupError, FileNotFoundError):
            return None
        except ValueError:
            return None
        return _content_of(value)

    async def write_memory(self, program_id: int, content: str) -> None:
        await _maybe_await(self.store.write(program_id, MEMORY_FILE, content, by_program=True))

    async def resolve(self, program_id: int, name: str) -> dict | None:
        """Find an enabled file by name (exact, then case-insensitive, then without '.md')."""
        wanted = (name or "").strip().strip("'\"")
        if not wanted:
            return None
        files = [f for f in await self.files(program_id) if f.get("enabled", True)]
        ordered = sorted(files, key=lambda f: 0 if f["scope"] == "program" else 1)
        for test in (
            lambda f: f["name"] == wanted,
            lambda f: f["name"].lower() == wanted.lower(),
            lambda f: f["name"].lower() == wanted.lower() + ".md",
        ):
            for entry in ordered:
                if test(entry):
                    return entry
        return None


def _result(ok: bool, text: str) -> dict:
    return {"ok": ok, "text": text, "images": [], "meta": {}}


class ServerTools:
    """Executes brain_read / brain_search / memory_write. Results have programd's result shape."""

    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.brain = BrainAccess(ctx)

    async def execute(self, program: dict, name: str, args: dict, hide: Callable[[str], str] | None = None) -> dict:
        """``hide``: what the text of a brain file goes through first, before anything is looked for in it."""
        try:
            if name == "brain_read":
                return await self.brain_read(program, args, hide)
            if name == "brain_search":
                return await self.brain_search(program, args, hide)
            if name == "memory_write":
                return await self.memory_write(program, args)
        except Exception as exc:        # a broken store must not take the run down
            log.exception("server tool %s failed", name)
            return _result(False, "%s failed: %s" % (name, exc))
        return _result(False, "Unknown server tool: %s" % name)

    async def brain_read(self, program: dict, args: dict, hide: Callable[[str], str] | None = None) -> dict:
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            return _result(False, "brain_read needs a 'name' (the file name as listed in your instructions).")
        entry = await self.brain.resolve(program["id"], name)
        if entry is None:
            names = sorted(f["name"] for f in await self.brain.files(program["id"]) if f.get("enabled", True))
            listing = ", ".join(names) if names else "(you have no brain files)"
            return _result(False, "No brain file named '%s'. Available: %s" % (name.strip(), listing))
        text = await self.brain.read(program["id"], entry["name"], entry["scope"])
        if text is None:
            return _result(False, "Brain file '%s' could not be read." % entry["name"])
        text = hide(text) if hide is not None else text
        header = "# %s (%s brain file, %d chars)\n\n" % (entry["name"], entry["scope"], len(text))
        if len(text) > READ_CAP:
            text = text[:READ_CAP] + "\n\n… [file truncated at %d chars; use brain_search to find later parts]" % READ_CAP
        return _result(True, header + text)

    async def brain_search(self, program: dict, args: dict, hide: Callable[[str], str] | None = None) -> dict:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return _result(False, "brain_search needs a 'query'.")
        query = query.strip()
        phrase = query.lower()
        terms = [t for t in re.findall(r"[\w.@/-]+", phrase) if len(t) > 1] or [phrase]
        hits: list[tuple[float, str, int, str]] = []
        searched = 0
        for entry in await self.brain.files(program["id"]):
            if not entry.get("enabled", True):
                continue
            text = await self.brain.read(program["id"], entry["name"], entry["scope"])
            if not text:
                continue
            text = hide(text) if hide is not None else text
            searched += 1
            name_bonus = 0.5 if any(term in entry["name"].lower() for term in terms) else 0.0
            for number, line in enumerate(text.splitlines(), start=1):
                low = line.lower()
                if not low.strip():
                    continue
                matched = sum(1 for term in terms if term in low)
                if not matched:
                    continue
                score = matched / len(terms) + (1.0 if phrase in low else 0.0) + name_bonus
                if line.lstrip().startswith("#"):
                    score += 0.25
                hits.append((score, entry["name"], number, " ".join(line.split())[:300]))
        if not hits:
            return _result(True, "No matches for '%s' in %d brain file(s)." % (query, searched))
        hits.sort(key=lambda h: (-h[0], h[1], h[2]))
        shown = hits[:SEARCH_MAX_HITS]
        lines = ["%d match(es) for '%s' (showing %d). Open a file with brain_read for context."
                 % (len(hits), query, len(shown))]
        lines += ["%s:%d: %s" % (name, number, line) for _, name, number, line in shown]
        return _result(True, "\n".join(lines))

    async def memory_write(self, program: dict, args: dict) -> dict:
        content = args.get("content")
        mode = args.get("mode") or "append"
        if not isinstance(content, str) or not content.strip():
            return _result(False, "memory_write needs non-empty 'content'.")
        if mode not in ("append", "replace"):
            return _result(False, "memory_write mode must be 'append' or 'replace'.")
        if self.brain.store is None:
            return _result(False, "Brain storage is not available.")
        content = content.strip()
        if mode == "append":
            existing = (await self.brain.read(program["id"], MEMORY_FILE) or "").rstrip()
            new_text = (existing + "\n\n" + content if existing else content) + "\n"
        else:
            new_text = content + "\n"
        if len(new_text) > MEMORY_CAP:
            if mode == "append":
                return _result(False, (
                    "MEMORY.md would be %d chars; the limit is %d. Nothing was saved. Consolidate: call "
                    "memory_write with mode 'replace' and a shorter, reorganised version of the whole file "
                    "(read it first with brain_read 'MEMORY.md').") % (len(new_text), MEMORY_CAP))
            return _result(False, "Content is %d chars; MEMORY.md is limited to %d. Nothing was saved."
                           % (len(new_text), MEMORY_CAP))
        await self.brain.write_memory(program["id"], new_text)
        events = getattr(self.ctx, "events", None)
        if events is not None:
            try:
                events.publish("brain.updated", {"program_id": program["id"]})
            except Exception:
                log.exception("publishing brain.updated failed")
        return _result(True, "Saved. MEMORY.md is now %d of %d chars." % (len(new_text), MEMORY_CAP))
