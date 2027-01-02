"""The coding agent of the Code tab (SPEC "Deviations", Code tab): sessions, their runs, models and approvals.

The agent is this process. It calls the model through the user's providers with the same client as the chat (llm.py),
so a provider's key never gets near the program, and it has files read, changed and commands run by the program's tool
daemon (``ctx.programd.code``), as the program's own user. What needs a card is decided in code_rules.py. The admin
rules are asked as well (code_admin.py), before every call of a model and of a tool: they can add a card or a refusal.

One session of a program works at a time: two would change the same files. The chat is separate and can work at
the same time. The kill switch, STOP, pausing the program and an upgrade count here as well: runtime.py calls
``kill``, ``stop_program`` and ``busy``."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import logging
import posixpath
import re
import uuid
from typing import Any

import aiohttp

from cybertron_common.redact import Redactor

from . import code_admin, code_rules, code_store, code_teams, code_tools, compact, secret_guard, serialize, team_tools
from .admin import ASK, BLOCK
from .admin import Verdict as AdminVerdict
from .api_util import ApiError, refuse_while_frozen
from .llm import FINISH_CONTEXT, LLMClient, LLMError, LLMResult, ProviderConfig, explain_error
from .programd_client import ProgramdError
from .runtime import _HIDDEN, _well_formed, clip_result, is_context_overflow, reasoning_fallback
from .serialize import dumps, now_iso

log = logging.getLogger("cybertron.code")

MIN_CONTEXT = 64000
STANDARD_CONTEXT = 64000        # what a provider has when nobody entered a number (api_providers.py)
MAX_TEXT = 100_000              # one message of the user
MAX_COMMAND = 20_000            # longer ones cannot be read on a card
MAX_WRITE = 1_000_000
CARD_TEXT = 20_000              # of a text shown on a card or kept with a tool card
INSTRUCTIONS_MAX = 32 * 1024
VIEW_MAX = 512 * 1024
HELPER_STEPS = 25
DELTA_S, PERSIST_S = 0.05, 2.0
APPROVAL_TTL_S = 24 * 3600
STOP_WAIT_S = 10
PAUSE_LOOK_S = 0.5
RESULT_WAIT_S = 3               # for what a stopped command has changed
MAX_BAD_STEPS = 3
TOOL_PREFIX = "code_"           # of approvals.tool; no tool of the chat is called like that
MAX_LATER = 200                 # files that run later, kept for the next card
MAX_CARDS = 5                   # for one command, when such files change each time before it runs

DENIED = "The user said no to this. Do not try it another way; go on without it, or ask what to do instead."
NOT_CHECKED = ("Not run: it could not be checked whether an earlier command left something in the home folder that would run with network, for "
               "example because there are too many files. Tell the user.")
IN_THE_WAY = " This is in the way: %s."
AGAIN = "You are asked again: files that other tools run or read later changed after you approved this, and before it was run. "
NOWHERE = ("A command without network can write only below the home folder, and in $TMPDIR, also when the user approves it. "
           "Write to \"$TMPDIR/name\" or to the project folder.")
RULED_OUT = "A rule of the user does not allow this. Do not try it another way."
PLAN_ONLY = "Not possible in plan mode: nothing is changed there. Describe the change in your plan."
NOBODY = "Nobody answered the approval card, so this was not done."
CANCELLED = "Stopped by the user before it finished."
SKIPPED = "[Files that a rule of the user covers were left out. read_file tells you about a single one.]"
CONTEXT_CUT = ("The conversation filled the model's context window before this call was complete, so it was not carried out. Earlier "
               "conversation is being condensed. Make the call again, in smaller steps if it writes a lot.")
TOO_LONG = ("This file is run or read by other tools later, so the user has to see all of what is written, and this is too long for a card. "
            "Write it in smaller parts.")
CHANGED_MEANWHILE = ("Not run: files that are run or read by other tools later changed again each time the user had approved this. Something is "
                     "still changing them. Tell the user.")
HEAVY_OFF = "Heavy coding is off for this program. Turn it on in the program's Settings tab to work with the coding agent."
HIDDEN_IN_FILE = ("Not done: the text contains \"[secret ... hidden]\", which stands where the value of a secret was taken out. Written to a file it would "
                  "replace the real value. Use edit_file for the other lines, and leave the ones with a secret as they are.")
HIDDEN_IN_COMMAND = ("Not run: the command contains \"[secret ... hidden]\", which stands where the value of a secret was taken out. Commands do not get "
                     "the secrets of the program's resources. If one is needed, tell the user.")
# A long line in the results of a search (code.py of programd). What comes after it is the next result, not the other half.
_LONG_LINE = re.compile(r"(?m)^.*" + re.escape(" [... line cut]") + r"$\n?")
INTERRUPTED = "The server restarted while this was running."
MODEL_CALL = "model_call"       # on a card: a rule about costs, tokens or hours wants to know whether the run goes on
HELPER_ASKS = ("A rule of the user wants to be asked about this, and nobody is asked on behalf of a helper. Go on without it, and say so in "
               "your answer, so that the agent can do it itself.")
NOT_ALLOWED_ON = "Stopped, because you did not allow this run to go on. "
RULES_MEANWHILE = "Not done: the user's rules changed each time while the user was being asked. Tell the user."


def _new_question(now: AdminVerdict, tool: dict) -> bool:
    """Does a rule want to ask that the answered card did not show? It may have been added while the card was waiting."""
    shown = ((tool.get("rule") or {}).get("text") or "").split("\n")
    return now.action == ASK and any(line not in shown for line in now.text.split("\n"))


class _Failed(Exception):
    """The run cannot go on; the text is for the user."""


class _Halted(Exception):
    """An admin rule ends the run; the text is for the user."""


class _Run:
    def __init__(self, program_id: int, session_id: int):
        self.program_id, self.session_id = program_id, session_id
        self.info = code_admin.new_run(program_id, session_id)      # how the admin rules know it
        self.task: asyncio.Task | None = None
        self.live: _Stream | None = None
        self.approval: tuple[int, asyncio.Future] | None = None
        self.can_cut = True
        self.home = ""
        self.folder = ""                        # of the session, below the home folder, with links followed
        self.instructions = ""
        self.accepting = True                   # False once it has looked for messages for the last time, or has to stop
        self.full = False                       # the last answer was cut off because the context window was full


class _Stream:
    """One answer of the model while it arrives: a message that grows."""

    def __init__(self, service: "CodeService", run: _Run):
        self.service, self.run = service, run
        self.text = {"content": "", "reasoning": ""}
        self.sent = {"content": 0, "reasoning": 0}
        self.mid: int | None = None
        self.loop = asyncio.get_running_loop()
        self.timer: asyncio.TimerHandle | None = None
        self.saved = self.loop.time()
        self.red = service._red(run.program_id)
        self.hide = {kind: self.red.stream() for kind in self.text}     # the value of a secret can come in two pieces

    def on_delta(self, kind: str, text: str) -> None:
        if kind in self.text and text:
            self._take(kind, self.hide[kind].feed(text))

    def _take(self, kind: str, text: str) -> None:
        if not text:
            return
        self.text[kind] += text
        if self.mid is None:
            if not (self.text["content"].strip() or self.text["reasoning"].strip()):
                return
            self.run.live = self
            self.mid = self.service._say(self.run.session_id, "assistant", "text", streaming=True)
        if self.timer is None:
            self.timer = self.loop.call_later(DELTA_S, self.flush)

    def flush(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.mid is None:
            return
        for kind, text in self.text.items():
            start = self.sent[kind]
            if len(text) > start:
                self.sent[kind] = len(text)
                self.service.ctx.events.publish("code.delta", {
                    "program_id": self.run.program_id, "session_id": self.run.session_id, "message_id": self.mid,
                    "field": kind, "text": text[start:], "offset": start})
        if self.loop.time() - self.saved > PERSIST_S:
            self.saved = self.loop.time()
            self._store()

    def _store(self) -> None:
        red = self.service._red(self.run.program_id)        # as of now: one may have been stored since the answer began
        self.service.db.x("UPDATE code_messages SET content=?, reasoning=? WHERE id=?",
                          (red.text(_well_formed(self.text["content"])), red.text(_well_formed(self.text["reasoning"])), self.mid))

    def finish(self, result: LLMResult | None = None) -> None:
        for kind, stream in self.hide.items():
            self._take(kind, stream.flush())
        self.flush()
        self.run.live = None
        if result is not None:
            self.text = {"content": self.red.text(result.content or ""), "reasoning": self.red.text(result.reasoning or "")}
        if self.mid is None:
            if any(t.strip() for t in self.text.values()):
                self.service._say(self.run.session_id, "assistant", "text", self.text["content"], self.text["reasoning"])
            return
        self._store()
        self.service._publish_message(self.mid)


def _home_path(path: str) -> str:
    if path == ".":
        return "~ (who may open the home folder)"
    return ("" if path.startswith("/") else "~/") + code_store.visible(path)


class CodeService:
    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.db = ctx.db
        self.runs: dict[int, _Run] = {}             # program id -> the session that works
        self.leaving: set[int] = set()              # programs that are being deleted: nothing may start there
        self._teams: asyncio.Task | None = None     # sets up teams that were made before there was code_teams.py
        self._http: aiohttp.ClientSession | None = None
        self._quirks: dict[tuple, set[str]] = {}
        self._modes: dict[tuple, str] = {}
        self._ratios: dict[tuple, float] = {}
        self.backoff = 1.0

    # -- lifecycle ------------------------------------------------------------------------------
    def start(self) -> None:
        """After a restart nothing runs. The runtime has expired the approvals already."""
        for row in self.db.q("SELECT id, program_id FROM code_sessions WHERE status<>'idle' AND status<>'error'"):
            self._log_cut_off(row)
            self._close_tools(row["id"], INTERRUPTED)
            self._say(row["id"], "system", "notice", "The server restarted while this session was working. Write a message to go on.")
            self.db.x("UPDATE code_sessions SET status='idle', detail='' WHERE id=?", (row["id"],))
        for row in self.db.q("SELECT DISTINCT session_id AS id FROM code_messages WHERE unread=1"):
            code_store.take_unread(self.db, row["id"])
        self._teams = asyncio.get_running_loop().create_task(code_teams.catch_up(self.ctx))

    async def close(self) -> None:
        if self._teams is not None:
            self._teams.cancel()
            await asyncio.gather(self._teams, return_exceptions=True)
        await self._end(list(self.runs.values()))
        if self._http is not None:
            await self._http.close()

    # -- what runtime.py and programs.py ask for ------------------------------------------------------
    def busy(self) -> list[int]:
        return sorted(self.runs)

    def halt(self, program_id: int | None = None) -> list[_Run]:
        """Stop at once, before anything is awaited. ``_end`` waits for it."""
        runs = [run for pid, run in self.runs.items() if program_id in (None, pid)]
        for run in runs:
            run.accepting = False
            if run.task is not None:
                run.task.cancel()
        return runs

    async def _end(self, runs: list[_Run]) -> None:
        for run in runs:
            run.accepting = False
            if run.task is not None:
                run.task.cancel()
        tasks = [run.task for run in runs if run.task is not None]
        if tasks:
            await asyncio.wait(tasks, timeout=STOP_WAIT_S)

    async def stop_program(self, program_id: int) -> None:
        await self._end(self.halt(program_id))

    async def kill(self, halted: list[_Run]) -> None:
        await self._end(halted)

    # -- models and their context ------------------------------------------------------------------------
    def models(self, program: dict) -> list[dict]:
        """What can be picked: each provider with its model, and the program's own model setting."""
        rows = self.db.q("SELECT * FROM providers ORDER BY is_default DESC, id")
        out = [self._option(row, "") for row in rows if ProviderConfig.from_row(row).model]
        own = self._own_choice(program)
        if own is not None and own[1]:
            option = self._option(*own)
            if not any(o["provider_id"] == option["provider_id"] and o["model"] == option["model"] for o in out):
                out.insert(0, option)
        return out

    def _own_choice(self, program: dict) -> tuple[dict, str] | None:
        """The provider and model the chat of this program uses (as Runtime._provider_for)."""
        row = (self.db.one("SELECT * FROM providers WHERE id=?", (program.get("provider_id"),))
               or self.db.one("SELECT * FROM providers ORDER BY is_default=1 DESC, id LIMIT 1"))
        if row is None:
            return None
        model = (program.get("model") or "").strip()
        return row, model or ProviderConfig.from_row(row).model

    @staticmethod
    def _option(row: dict, model: str) -> dict:
        cfg = ProviderConfig.from_row(row)
        model = model or cfg.model
        # The number in a provider's settings is about the model that is set there, not about others it offers.
        size = row.get("context_tokens") if model == cfg.model else None
        size = size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else None
        # A new provider has the standard value until somebody enters the real one, and it is just the minimum here:
        # whether anybody has looked it up cannot be told, so it counts as not known.
        assumed = size == STANDARD_CONTEXT
        size = None if assumed else size
        return {"provider_id": row["id"], "provider_name": cfg.name, "protocol": cfg.protocol, "model": model,
                "context_tokens": size, "assumed": assumed, "fits": None if size is None else size >= MIN_CONTEXT,
                "is_default": bool(row.get("is_default"))}

    def default_choice(self, program: dict) -> dict | None:
        own = self._own_choice(program)
        return self._option(*own) if own is not None and own[1] else None

    def _check_model(self, option: dict, accepted: bool) -> None:
        name = "%s (%s)" % (option["model"], option["provider_name"])
        if option["fits"] is None and not accepted:
            raise ApiError(409, "Cybertron does not know how much %s can read at once. Coding needs at least %s tokens. Use it "
                                "only if you know that it has that much." % (name, f"{MIN_CONTEXT:,}"), code="context_unknown")
        if option["fits"] is False:
            raise ApiError(409, "%s can read %s tokens at once, and coding needs at least %s. Pick another model for this session."
                           % (name, f"{option['context_tokens']:,}", f"{MIN_CONTEXT:,}"), code="context_too_small")

    def _pick(self, program: dict, provider_id: Any, model: str, accepted: bool) -> dict:
        if provider_id is None:
            option = self.default_choice(program)
            if option is None:
                raise ApiError(409, "No model is set up yet. Add one in Settings > LLM Providers.", code="no_model")
        else:
            row = self.db.one("SELECT * FROM providers WHERE id=?", (provider_id,))
            if row is None:
                raise ApiError(404, "No such provider")
            option = self._option(row, model)
            if not option["model"]:
                raise ApiError(409, "No model is chosen for this provider yet. Pick one in Settings > LLM Providers.", code="no_model")
        self._check_model(option, accepted)
        return option

    # -- sessions ---------------------------------------------------------------------------------
    def session(self, program_id: int, session_id: int) -> dict:
        row = self.db.one("SELECT * FROM code_sessions WHERE id=? AND program_id=?", (session_id, program_id))
        if row is None:
            raise ApiError(404, "No such session")
        return row

    def _heavy(self, program: dict) -> None:
        if not code_store.heavy(self.db, program["id"]):
            raise ApiError(409, HEAVY_OFF, code="heavy_off")

    # For team_templates.py, which code_teams.py builds on and so cannot ask it directly.
    def coding_roles(self) -> dict[str, list[str]]:
        return {template: list(roles) for template, roles in code_teams.CODING_ROLES.items()}

    def coding_programs(self, programs: list[dict]) -> list[dict]:
        return code_teams.coding_programs(self.db, programs)

    async def set_heavy(self, program: dict, on: bool) -> None:
        """The switch in the program's settings. Off also ends what is under way."""
        code_store.set_setting(self.db, program, heavy=int(on))
        self.ctx.audit.log("user", "code.heavy", {"slug": program["slug"], "on": on})
        self.ctx.events.publish("code.settings", {"program_id": program["id"], "heavy_coding": on})
        if not on:
            await self.stop_program(program["id"])

    def create(self, program: dict, *, folder: str, mode: str, provider_id: Any, model: str, accepted: bool) -> dict:
        self._heavy(program)
        option = self._pick(program, provider_id, model, accepted)
        stamp = now_iso()
        sid = self.db.x(
            "INSERT INTO code_sessions(program_id, slug, program_created, title, folder, mode, provider_id, model, accepted, status, "
            "detail, todos, created_at, updated_at) VALUES(?,?,?,'',?,?,?,?,?,'idle','','[]',?,?)",
            (program["id"], program["slug"], program["created_at"], folder, mode, option["provider_id"], option["model"],
             option["model"] if option["fits"] is None else None, stamp, stamp))
        self.ctx.audit.log("user", "code.session", {"slug": program["slug"], "session": sid, "model": option["model"]})
        self._publish_session(sid)
        return code_store.session(self.session(program["id"], sid))

    def update(self, program: dict, session_id: int, *, title: str | None, mode: str | None, provider_id: Any, model: str,
               accepted: bool) -> dict:
        row = self.session(program["id"], session_id)
        values: dict[str, Any] = {}
        if title is not None:
            values["title"] = title
        if mode is not None:
            values["mode"] = mode
        if provider_id is not None:
            option = self._pick(program, provider_id, model, accepted)
            values.update(provider_id=option["provider_id"], model=option["model"],
                          accepted=option["model"] if option["fits"] is None else None)
        if values:
            self._set(row["id"], **values)
        return code_store.session(self.session(program["id"], session_id))

    async def delete(self, program: dict, session_id: int) -> None:
        self.session(program["id"], session_id)
        await self.stop(program["id"], session_id)
        code_store.remove_session(self.db, session_id)
        self.ctx.audit.log("user", "code.session_delete", {"slug": program["slug"], "session": session_id})
        self.ctx.events.publish("code.session_deleted", {"program_id": program["id"], "session_id": session_id})

    def messages(self, session_id: int, before: int | None, limit: int) -> tuple[list[dict], bool]:
        rows = self.db.q("SELECT * FROM code_messages WHERE session_id=? AND id<? ORDER BY id DESC LIMIT ?",
                         (session_id, before or 2**62, limit + 1))
        live = next((run.live for run in self.runs.values() if run.session_id == session_id and run.live is not None), None)
        out = []
        for row in reversed(rows[:limit]):
            streaming = live is not None and live.mid == row["id"]
            if streaming:               # as far as it was sent, so that the next piece fits
                row.update({kind: text[:live.sent[kind]] for kind, text in live.text.items()})
            out.append(code_store.message(row, streaming))
        return out, len(rows) > limit

    async def send(self, program: dict, session_id: int, text: str) -> None:
        row = self.session(program["id"], session_id)
        self._heavy(program)
        text = self._red(program["id"]).text(text)          # before it is cut for the title, and kept for the model
        run = self.runs.get(program["id"])
        if run is not None and run.session_id == session_id and not run.accepting and run.task is not None:
            await asyncio.wait({run.task}, timeout=STOP_WAIT_S)     # it is stopping: this is for the next run
            row = self.session(program["id"], session_id)
            program = self.db.one("SELECT * FROM programs WHERE id=?", (program["id"],)) or program
            self._heavy(program)
            run = self.runs.get(program["id"])
        if program["id"] in self.leaving:
            raise ApiError(409, "This program is being deleted.")
        if run is not None and run.session_id == session_id:
            if not run.accepting:
                raise ApiError(409, "This session is still stopping. Try again in a moment.", code="busy")
            self.db.x("UPDATE code_messages SET unread=1 WHERE id=?", (self._say(session_id, "user", "text", text),))
            return
        if run is not None:
            raise ApiError(409, "Another coding session of this program is working. Wait for it, or stop it first.", code="busy")
        refuse_while_frozen(self.ctx)
        if self._killed():
            raise ApiError(409, "The kill switch is on. Turn it off before giving programs new work.")
        updates = getattr(self.ctx, "updates", None)
        held = updates.hold() if updates is not None else ""
        if held:
            raise ApiError(409, held)
        if program.get("paused"):
            raise ApiError(409, "This program is paused. Resume it first.")
        self._provider(row)
        if not row["title"]:
            self._set(session_id, title=" ".join(text.split())[:80])
        self._say(session_id, "user", "text", text)
        code_store.add_history(self.db, session_id, {"role": "user", "content": text})
        run = self.runs[program["id"]] = _Run(program["id"], session_id)
        self._set(session_id, status="working", detail="")
        run.task = asyncio.get_running_loop().create_task(self._work(run))
        run.task.add_done_callback(lambda _: self._never_began(run))

    async def stop(self, program_id: int, session_id: int) -> None:
        run = self.runs.get(program_id)
        if run is not None and run.session_id == session_id:
            await self._end([run])

    # -- small things ------------------------------------------------------------------------------
    def _killed(self) -> bool:
        return bool(getattr(self.ctx.runtime, "kill", False)) or str(self.db.get_setting("kill", "0")) == "1"

    def _program(self, program_id: int) -> dict:
        row = self.db.one("SELECT * FROM programs WHERE id=?", (program_id,))
        if row is None:
            raise _Failed("The program is gone.")
        return row

    def _red(self, program_id: int | None) -> Redactor:
        """Takes the values of stored secrets out of what is kept, shown or sent to a model (secret_guard.py)."""
        guard = getattr(self.ctx, "guard", None)
        return guard.of(program_id) if guard is not None else secret_guard.NOTHING

    def _red_of(self, session_id: int) -> Redactor:
        row = self.db.one("SELECT program_id FROM code_sessions WHERE id=?", (session_id,))
        return self._red(row["program_id"] if row else None)

    def _set(self, session_id: int, **values: Any) -> None:
        red = self._red_of(session_id) if values.get("title") or values.get("detail") else secret_guard.NOTHING
        values = {k: red.text(v) if k in ("title", "detail") and v else v for k, v in values.items()}
        values["updated_at"] = now_iso()
        self.db.x("UPDATE code_sessions SET %s WHERE id=?" % ", ".join(k + "=?" for k in values), (*values.values(), session_id))
        self._publish_session(session_id)

    def _publish_session(self, session_id: int) -> None:
        row = self.db.one("SELECT * FROM code_sessions WHERE id=?", (session_id,))
        if row is not None:
            self.ctx.events.publish("code.session", {"program_id": row["program_id"], "session": code_store.session(row)})

    def _say(self, session_id: int, role: str, kind: str, content: str = "", reasoning: str = "", tool: dict | None = None,
             streaming: bool = False) -> int:
        red = self._red_of(session_id)
        content, reasoning, tool = red.text(content), red.text(reasoning), red.value(tool)
        mid = self.db.x("INSERT INTO code_messages(session_id, role, kind, content, reasoning, tool, created_at) VALUES(?,?,?,?,?,?,?)",
                        (session_id, role, kind, _well_formed(content), _well_formed(reasoning), dumps(tool) if tool else None, now_iso()))
        self._publish_message(mid, streaming)
        return mid

    def _publish_message(self, mid: int, streaming: bool = False) -> None:
        row = self.db.one("SELECT m.*, s.program_id FROM code_messages m JOIN code_sessions s ON s.id=m.session_id WHERE m.id=?", (mid,))
        if row is not None:
            self.ctx.events.publish("code.message", {"program_id": row["program_id"], "message": code_store.message(row, streaming)})

    def _show_tool(self, mid: int, tool: dict) -> None:
        row = self.db.one("SELECT session_id FROM code_messages WHERE id=?", (mid,))
        if row is not None:
            tool = self._red_of(row["session_id"]).value(tool)
        self.db.x("UPDATE code_messages SET tool=? WHERE id=?", (dumps(tool), mid))
        self._publish_message(mid)

    def _log_cut_off(self, row: dict) -> None:
        """The server was killed while a command was at work: nobody has logged that one, and it may have run."""
        program = self.db.one("SELECT slug FROM programs WHERE id=?", (row["program_id"],)) or {"slug": ""}
        for message in self.db.q("SELECT tool FROM code_messages WHERE session_id=? AND kind='tool' ORDER BY id DESC LIMIT 50", (row["id"],)):
            tool = serialize.loads(message["tool"], {})
            if tool.get("status") == "running" and tool.get("name") == code_rules.COMMAND:
                self.ctx.audit.log("program:" + program["slug"], "code." + code_rules.COMMAND, {
                    "session": row["id"], "what": code_tools.summary(code_rules.COMMAND, tool.get("args") or {}), "network": tool.get("outside") is True, "interrupted": True})

    def _close_tools(self, session_id: int, text: str) -> None:
        for row in self.db.q("SELECT id, tool FROM code_messages WHERE session_id=? AND kind='tool' ORDER BY id DESC LIMIT 50", (session_id,)):
            tool = serialize.loads(row["tool"], {})
            if tool.get("status") in ("running", "awaiting_approval"):
                self._show_tool(row["id"], {**tool, "status": "cancelled", "result": text})

    def _provider(self, row: dict) -> dict:
        """The provider's row for a session, checked again each time: its settings may have changed."""
        provider = self.db.one("SELECT * FROM providers WHERE id=?", (row["provider_id"],))
        if provider is None:
            raise ApiError(409, "The model of this session is not set up any more. Pick another one.", code="no_model")
        option = self._option(provider, row["model"] or "")
        self._check_model(option, accepted=row["accepted"] == option["model"])
        return provider

    # -- a run -------------------------------------------------------------------------------------
    async def _work(self, run: _Run) -> None:
        sid = run.session_id
        status, error = "idle", ""
        try:
            await self._prepare(run)
            await self._loop(run)
        except asyncio.CancelledError:
            self._say(sid, "system", "notice", "Stopped.")
        except _Halted as exc:
            self._say(sid, "system", "notice", str(exc))
        except (_Failed, ApiError) as exc:
            status, error = "error", str(exc)
        except Exception as exc:
            log.exception("coding session %s failed", sid)
            status, error = "error", "Something went wrong in Cybertron (%s). The log of the server has the details." % type(exc).__name__
        finally:
            # No await from here on: whoever is next finds everything in order.
            run.accepting = False
            if self.runs.get(run.program_id) is run:
                del self.runs[run.program_id]
            self.ctx.admin.code_run_ended(run.info)
            try:
                self._close_tools(sid, CANCELLED)
                code_store.take_unread(self.db, sid)        # not read any more, but part of the conversation
                if error:
                    error = self._red(run.program_id).text(error)       # before it is cut
                    self._say(sid, "system", "error", error)
                self._set(sid, status=status, detail=error[:300])
            except Exception:
                log.exception("coding session %s could not be closed", sid)

    def _never_began(self, run: _Run) -> None:
        """A task that is cancelled before its first step does nothing at all, not even its ``finally``."""
        if self.runs.get(run.program_id) is run:
            del self.runs[run.program_id]
            self._set(run.session_id, status="idle", detail="")

    async def _prepare(self, run: _Run) -> None:
        program, row = self._program(run.program_id), self._row(run)
        opened = await self.ctx.programd.code(program["slug"], "code-%d-open" % run.session_id, "folder", {"folder": row["folder"]})
        if not opened["ok"]:
            raise _Failed("The project folder could not be opened. " + opened["text"])
        run.home = str(opened["meta"].get("home") or "")[:300]
        run.folder = str(opened["meta"].get("path") or "")
        probe = await self.ctx.programd.code(program["slug"], "code-%d-probe" % run.session_id, "probe", {}, 30)
        run.can_cut = probe["ok"] and probe["meta"].get("offline") is True
        if not run.can_cut:
            self._say(run.session_id, "system", "notice", "Commands cannot be cut off from the network on this system, so you are "
                                                          "asked about every one of them.")
        folder = row["folder"] or "."
        real = opened["meta"].get("path")
        places = [folder]
        while places[-1] not in ("", "."):
            places.append(posixpath.dirname(places[-1]) or ".")
        for place in places:            # the nearest one counts
            # Where it really is: a link in somebody else's project must not get around the rules about reading.
            where = await self.ctx.programd.code(program["slug"], "code-%d-where" % run.session_id, "where", {"path": "AGENTS.md", "folder": place})
            path = where["meta"].get("path")
            if not where["ok"] or not isinstance(path, str) or where["meta"].get("exists") is not True:
                continue
            if code_rules.judge("read_file", rules=code_store.get_rules(self.db, program["id"]), ask_mode=False, path=path,
                                folder=real if isinstance(real, str) else posixpath.normpath(folder)).effect != "allow":
                self._say(run.session_id, "system", "notice", "AGENTS.md was not read: one of your rules covers it.")
                break
            rule = await code_admin.check_tool(self.ctx, run.info, program, "read_file", {"path": "AGENTS.md"}, place, path)
            if rule.action:
                self._say(run.session_id, "system", "notice", "AGENTS.md was not read before the work began. " + rule.text)
                break
            text = (await self.read_file(program["slug"], path, INSTRUCTIONS_MAX) or {}).get("text")
            if text and text.strip():
                run.instructions = team_tools.mask_whole(self._red(program["id"]).text(text), self._secrets(program["id"]))
                break

    def _row(self, run: _Run) -> dict:
        row = self.db.one("SELECT * FROM code_sessions WHERE id=?", (run.session_id,))
        if row is None:
            raise _Failed("The session is gone.")
        return row

    async def _gate(self, run: _Run) -> None:
        """Wait here while the program is paused."""
        paused = False
        while self._program(run.program_id).get("paused"):
            if not paused:
                paused = True
                self._set(run.session_id, status="paused", detail="The program is paused")
            await asyncio.sleep(PAUSE_LOOK_S)
        if paused:
            self._set(run.session_id, status="working", detail="")

    async def _loop(self, run: _Run) -> None:
        bad = 0
        limit = int(self._program(run.program_id).get("max_steps") or 80)
        for _ in range(limit):
            await self._gate(run)
            code_store.take_unread(self.db, run.session_id)
            row = self._row(run)
            result = await self._model_step(run, row)
            calls = self._record(run, result)
            if not calls:
                if run.full:
                    self._say(run.session_id, "system", "notice", "The conversation filled the model's context window, so the answer was cut "
                                                                  "off. It is condensed before the next step.")
                elif (result.finish_reason or "").lower() in ("length", "max_tokens"):
                    self._say(run.session_id, "system", "notice", "The answer was cut off at the model's output limit.")
                run.accepting = code_store.has_unread(self.db, run.session_id)      # nothing is awaited from here to the end of the run
                if run.accepting:
                    continue
                return
            bad = bad + 1 if all(call["error"] for call in calls) else 0
            if bad >= MAX_BAD_STEPS:
                raise _Failed("The model keeps calling tools in a way that does not work. Try again, or pick another model.")
            for call in calls:
                await self._gate(run)
                text = self._red(run.program_id).text(await self._tool(run, call))
                code_store.add_history(self.db, run.session_id, {"role": "tool", "tool_call_id": call["id"], "content": text or "(no output)"})
        self._say(run.session_id, "system", "notice", "Stopped after %d steps (the program's step limit). Write a message to go on." % limit)

    # -- the model -----------------------------------------------------------------------------------
    def _session(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        return self._http

    def _client(self, row: dict) -> tuple[LLMClient, str, tuple, int]:
        """(client, model, what its habits are kept under, how much it can read at once)"""
        found = self._provider(row)
        provider = ProviderConfig.from_row(found)
        model = row["model"] or provider.model
        key = (provider.id, provider.base_url, model, json.dumps(provider.extra_body, sort_keys=True, default=str))
        client = LLMClient(provider, session=self._session(), backoff_base=self.backoff, quirks=self._quirks.setdefault(key, set()))
        # Not known: the user has said that it is at least the minimum.
        return client, model, key, self._option(found, model)["context_tokens"] or MIN_CONTEXT

    async def _ask(self, run: _Run, client: LLMClient, model: str, key: tuple, system: str, history: list[dict], tools: list[dict],
                   on_delta: Any = None) -> LLMResult:
        """One call, with the provider's rule about sending its reasoning back found out as in the chat."""
        mode = self._modes.get(key, "all")
        clean = compact.sanitize(history)
        last_user = max((i for i, m in enumerate(clean) if m.get("role") == "user"), default=-1)
        tried = {mode}
        while True:
            messages = [{"role": "system", "content": system}]
            for i, msg in enumerate(clean):
                drop = mode == "none" or (mode == "run" and (i < last_user or not msg.get("tool_calls")))
                messages.append({k: v for k, v in msg.items() if not (k.startswith("_") or (drop and k == "reasoning_content"))})
            estimate = compact.estimate_tokens(messages) + compact.estimate_tokens(tools)
            try:
                result = await self._counted(run, client, model, estimate, client.chat(messages, tools=tools, model=model, on_delta=on_delta))
            except LLMError as exc:
                following = reasoning_fallback(exc, mode, tried)
                if following is None:
                    raise
                mode = following
                tried.add(mode)
                continue
            self._modes[key] = mode
            self._count(run, result, key, estimate)
            return result

    async def _counted(self, run: _Run, client: LLMClient, model: str, estimate: int, call: Any) -> LLMResult:
        """One request, counted for the admin rules about costs and tokens, also when it fails or is broken off."""
        facts = {"run_id": run.info["run_id"], "program_id": run.program_id, "provider_id": client.cfg.id, "model": model, "estimate": estimate}
        try:
            result = await call
        except BaseException as exc:
            self.ctx.admin.note("model_call", status="error" if isinstance(exc, Exception) else "cancelled", usage={}, **facts)
            raise
        self.ctx.admin.note("model_call", status="ok", usage=result.usage or {}, content=result.content or "", **facts)
        return result

    def _count(self, run: _Run, result: LLMResult, key: tuple, estimate: int) -> None:
        usage = result.usage or {}
        numbers = [n if isinstance(n := usage.get(k), int) and n > 0 else 0 for k in ("prompt_tokens", "completion_tokens")]
        self.db.x("UPDATE code_sessions SET prompt_tokens=COALESCE(prompt_tokens,0)+?, completion_tokens=COALESCE(completion_tokens,0)+? "
                  "WHERE id=?", (*numbers, run.session_id))
        if numbers[0] and estimate >= 2000:
            self._ratios[key] = compact.clamp_ratio(numbers[0] / estimate)

    def _too_full(self, client: LLMClient, key: tuple, size: int, system: str, history: list[dict], tools: list[dict]) -> None:
        """It did not fit, so the estimate is too low: count more per text from now on (as Runtime._note_overflow)."""
        estimate = sum(compact.estimate_tokens(part) for part in (system, history, tools))
        room = size - min(client.cfg.max_output_tokens or compact.DEFAULT_OUTPUT_RESERVE, size // 2)
        old = self._ratios.get(key, 1.0)
        self._ratios[key] = compact.clamp_ratio(max(old * 1.25, 1.1 * room / max(estimate, 1)))

    async def _shrink(self, run: _Run, client: LLMClient, model: str, key: tuple, size: int, system: str, history: list[dict], tools: list[dict],
                      force: bool = False) -> tuple[list[dict], str]:
        """The history so that it fits the model's context, as in the chat (compact.py)."""
        cfg = client.cfg
        overhead = compact.estimate_tokens(system) + compact.estimate_tokens(tools)
        reserve = cfg.max_output_tokens or compact.DEFAULT_OUTPUT_RESERVE
        ratio = self._ratios.get(key, 1.0)
        if not force and not compact.needs_compaction(history, size, overhead, reserve, ratio):
            return history, "none"

        async def summarize(request: list[dict]) -> str:
            cap = 8000 if cfg.protocol == "anthropic" else 2000
            return (await self._counted(run, client, model, compact.estimate_tokens(request), client.chat(
                request, model=model, max_tokens=min(cfg.max_output_tokens or cap, cap)))).content
        return await compact.compact(history, size, summarize, overhead, force=force, reserve_tokens=reserve, ratio=ratio)

    async def _model_allowed(self, run: _Run, row: dict, client: LLMClient, model: str, system: str, history: list[dict], tools: list[dict]) -> None:
        """A rule can want a question before the run costs more or goes on at this hour, or end it (as Runtime._model_allowed)."""
        def size() -> int:
            return sum(compact.estimate_tokens(part) for part in (system, history, tools))
        admin, program = self.ctx.admin, self._program(run.program_id)
        verdict = await admin.before_model(program, run.info, client.cfg, model, size)
        for _ in range(MAX_CARDS):
            if verdict.action != ASK:
                break
            tool = {"name": MODEL_CALL, "args": {"model": model}, "result": ""}
            answer, mid = await self._ask_by_rule(run, program, row, tool, tool["args"], verdict)
            approved = answer == "approved"
            tool.update(status="ok" if approved else "denied", result="Allowed to go on." if approved else "Not allowed to go on.")
            self._show_tool(mid, tool)
            if not approved:
                raise _Halted((NOT_ALLOWED_ON if answer == "denied" else "Stopped, because nobody answered. ") + verdict.text)
            admin.model_approved(run.info, verdict)
            await self._gate(run)
            asked = (verdict.rule or {}).get("keys") or []
            verdict = await admin.before_model(self._program(run.program_id), run.info, client.cfg, model, size)     # a rule may be new
            if verdict.action != ASK or all(key in asked for key in (verdict.rule or {}).get("keys") or []):
                break                                               # nothing to ask, or only what was answered just now
        else:
            verdict = AdminVerdict(BLOCK, RULES_MEANWHILE)
        if verdict.action == BLOCK:
            raise _Halted(verdict.text)

    async def _model_step(self, run: _Run, row: dict) -> LLMResult:
        client, model, key, size = self._client(row)
        system = code_tools.system_prompt(self._program(run.program_id), row, run.home, run.instructions, run.can_cut)
        system += self.ctx.admin.rules.prompt(run.program_id)
        tools = code_tools.PLAN_TOOLS if row["mode"] == "plan" else code_tools.TOOLS
        await self._model_allowed(run, row, client, model, system, code_store.history(self.db, run.session_id), tools)
        for attempt in (0, 1):
            history = code_store.history(self.db, run.session_id)
            stream = _Stream(self, run)
            try:
                shorter, what = await self._shrink(run, client, model, key, size, system, history, tools, force=attempt > 0 or run.full)
                if what != "none":
                    red = self._red(run.program_id)         # a secret may have been stored while the summary was made
                    shorter = [secret_guard.clean_message(msg, red) for msg in shorter]
                    code_store.replace_history(self.db, run.session_id, shorter)
                    if what == "summarized":
                        self._say(run.session_id, "system", "notice", "Earlier conversation was condensed to fit the model's context window.")
                self._set(run.session_id, status="working", detail="thinking")
                result = await self._ask(run, client, model, key, system, shorter, tools, stream.on_delta)
                stream.finish(result)
                run.full = (result.finish_reason or "").lower() == FINISH_CONTEXT
                if run.full:
                    self._too_full(client, key, size, system, shorter, tools)
                return result
            except LLMError as exc:
                stream.finish()
                if attempt == 0 and stream.mid is None and is_context_overflow(exc):
                    self._too_full(client, key, size, system, history, tools)
                    continue
                raise _Failed(explain_error(exc, client.cfg, row["model"] or "")) from exc
            except asyncio.CancelledError:
                stream.finish()
                raise
        raise _Failed("The conversation does not fit this model's context window. Start a new session.")

    def _calls(self, result: LLMResult) -> list[dict]:
        calls, seen = [], set()
        finish = (result.finish_reason or "").lower()
        for n, raw in enumerate(result.tool_calls):
            cid = raw["id"] if raw["id"] not in seen else "%s_%d" % (raw["id"], n)
            seen.add(cid)
            args: Any = {}
            error = ""
            try:
                args = _well_formed(json.loads(raw.get("arguments") or "{}"))
                if not isinstance(args, dict):
                    args, error = {}, "The arguments must be a JSON object."
            except (ValueError, RecursionError):
                error = (CONTEXT_CUT if finish == FINISH_CONTEXT else "The output limit cut this call off, so it was not carried out. Make smaller steps, for example several edits "
                         "instead of one large file." if finish in ("length", "max_tokens") else "The arguments were not valid JSON. Call the tool again.")
            calls.append({"id": cid, "name": str(raw["name"]), "args": args, "error": error})
        return calls

    @staticmethod
    def _turn(result: LLMResult, calls: list[dict]) -> dict:
        msg: dict = {"role": "assistant", "content": _well_formed(result.content or "")}
        if result.reasoning_native and result.reasoning:
            msg["reasoning_content"] = _well_formed(result.reasoning)
        if calls:
            msg["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
                "name": c["name"], "arguments": json.dumps(c["args"], ensure_ascii=False)}} for c in calls]
        return msg

    def _record(self, run: _Run, result: LLMResult) -> list[dict]:
        calls = self._calls(result)
        if calls or (result.content or "").strip():
            code_store.add_history(self.db, run.session_id, secret_guard.clean_message(self._turn(result, calls), self._red(run.program_id)))
        return calls

    # -- tools ------------------------------------------------------------------------------------
    async def _tool(self, run: _Run, call: dict) -> str:
        """Carry out one call, with its card. Returns what the model reads."""
        name, args = call["name"], call["args"]
        said = self._red(run.program_id).value(args)        # without secrets, for all but the work itself. Before anything is cut
        tool = {"name": name, "args": self._shown_args(said), "status": "running", "result": ""}
        row = self._row(run)

        def refuse(text: str, status: str = "error") -> str:
            tool.update(status=status, result=text)
            self._say(run.session_id, "tool", "tool", tool=tool)
            return text
        known = {t["function"]["name"] for t in code_tools.TOOLS}
        if call["error"] or name not in known:
            return refuse(call["error"] or "Unknown tool '%s'. There are: %s." % (name[:80], ", ".join(sorted(known))))
        wrong = code_tools.check_args(name, args)
        if wrong:
            return refuse(wrong)
        mid = None
        if name in ("todo", "explore"):
            # Nothing that a rule about files or commands is about, but some rules are about every step.
            rule = await self._by_rules(run, name, args)
            if rule.action == ASK:
                whole = args
                if name == "todo":
                    whole = {"task": "\n".join("[%s] %s" % (t["status"], t["text"]) for t in code_tools.clean_todos(args["items"]))}
                    tool["args"] = self._shown_args(whole)
                for _ in range(MAX_CARDS):
                    answer, mid = await self._ask_by_rule(run, self._program(run.program_id), row, tool, whole, rule, mid)
                    if answer != "approved":
                        break
                    await self._gate(run)
                    rule = await self._by_rules(run, name, args, again=True)
                    if not _new_question(rule, tool):
                        break
                else:
                    rule = AdminVerdict(BLOCK, RULES_MEANWHILE)
                if answer != "approved" or rule.action == BLOCK:
                    text = rule.text if answer == "approved" else DENIED if answer == "denied" else NOBODY
                    tool.update(status="denied", result=text)
                    self._show_tool(mid, tool)
                    return text
                if name == "todo":
                    tool.update(status="ok")
                    self._show_tool(mid, tool)
            elif rule.action:
                return refuse(rule.text, "denied")
        if name == "todo":
            todos = code_tools.clean_todos(said["items"])
            self._set(run.session_id, todos=dumps(todos))
            return "The list has %d steps, %d of them done." % (len(todos), sum(t["status"] == "done" for t in todos))
        if name == "explore":
            return await self._explore(run, row, args["task"], tool, mid)
        program = self._program(run.program_id)
        verdict, path, problem = await self._judge(run, program, row, name, args)
        if problem:
            return refuse(problem)
        if verdict.effect == "deny":
            return refuse(PLAN_ONLY if row["mode"] == "plan" and name in code_rules.EDIT_TOOLS else RULED_OUT, "denied")
        if name in code_rules.EDIT_TOOLS:
            texts = [args.get(key) for key in ("content", "old", "new")]
            if verdict.whole and sum(len(code_store.visible(text)) for text in texts if text) > CARD_TEXT:
                return refuse(TOO_LONG)
            hidden = code_store.unseen(path, args.get("path"), args.get("content"), args.get("new"))
            if hidden:
                tool["unseen"] = hidden
            if verdict.effect == "allow" and code_store.unseen(path, args.get("path")):
                verdict = code_rules.Verdict("ask", code_rules.UNSEEN_REASON)
        # ``verdict`` stays what code_rules.py said: what the sandbox lets through rests on it, and an admin rule opens nothing.
        rule = await self._by_rules(run, name, args, path)
        if rule.action == BLOCK:
            return refuse(rule.text, "denied")
        if rule.action == ASK:
            tool["rule"] = {"text": rule.text}

        def failed(text: str, status: str = "error") -> str:
            if mid is None:
                return refuse(text, status)
            tool.update(status=status, result=text)
            self._show_tool(mid, tool)
            return text

        def log(ran: bool = True) -> None:
            self.ctx.audit.log("program:" + program["slug"], "code." + name + ("" if ran else "_not_run"), {
                "session": run.session_id, "what": code_tools.summary(name, said), "network": verdict.outside})
        card, seen_by, stuck = verdict, "", CHANGED_MEANWHILE
        for _ in range(MAX_CARDS):
            if verdict.effect == "ask" or rule.action == ASK:
                # It may be the second card of the same call: then the answer to the first one does not count any more.
                tool.pop("approval_id", None)
                tool.pop("approved", None)
                tool.update(reason=card.reason, outside=verdict.outside, wide=verdict.wide, private=verdict.private)
                shown: list[list[str]] = []
                if verdict.outside:
                    later, addresses, shown, _, problem = await self._look_later(run, program)
                    if problem:
                        return failed(problem)
                    lost = code_store.watch(self.db, program["id"]) == code_store.LOST
                    tool.update(later=[_home_path(p) for p in later], addresses=addresses, lost=lost)
                tool["status"] = "awaiting_approval"
                if mid is None:
                    mid = self._say(run.session_id, "tool", "tool", tool=tool)
                said = self._red(run.program_id).value(said)        # again: this can be a later card
                answer = await self._approve(run, program, row, name, said, path, card, mid, tool, said is args)
                if answer != "approved":
                    return failed(DENIED if answer == "denied" else NOBODY, "denied")
                tool.update(status="running", approved=True)
                self._show_tool(mid, tool)      # before the gate: the card has been answered, also while the program is paused
                await self._gate(run)
                # A rule may have been added, or a link may lead somewhere else, while the card was waiting.
                now = await self._by_rules(run, name, args, path, again=True)
                if now.action == BLOCK:
                    return failed(now.text, "denied")
                if _new_question(now, tool):
                    rule, tool["rule"], stuck = now, {"text": now.text}, RULES_MEANWHILE
                    continue
                stuck = CHANGED_MEANWHILE
                if verdict.outside:
                    code_store.set_setting(self.db, program, later=[], watch="")         # these have been shown
                    more, _, _, seen_by, problem = await self._look_later(run, program, shown)
                    if problem:
                        return failed(problem)
                    if more:
                        card = dataclasses.replace(verdict, reason=AGAIN + verdict.reason)
                        continue
            elif mid is None:
                mid = self._say(run.session_id, "tool", "tool", tool=tool)
            self._set(run.session_id, status="working", detail=("%s %s" % (name, code_tools.summary(name, said)))[:200])
            if name == code_rules.COMMAND:
                # Logged when it is known whether it ran. Without an answer, or when it was stopped, it may have.
                ran = True
                try:
                    result = await self._carry_out(run, program, row, name, args, path, verdict, seen_by)
                    ran = result["meta"].get("changed") is not True and result["meta"].get("ran") is not False
                finally:
                    log(ran)
                self._note_later(run, program, result["meta"])
            else:
                if name not in code_rules.READ_TOOLS:
                    log()
                result = await self._carry_out(run, program, row, name, args, path, verdict)
            # programd looks once more, right before a command with network, and does not run it when there is something new.
            if result["meta"].get("changed") is not True:
                break
            verdict = dataclasses.replace(verdict, effect="ask")        # whatever it was: now the user has to see it
            card = dataclasses.replace(verdict, reason=AGAIN + verdict.reason)
        else:
            return failed(stuck)
        if result["changes"]:
            self._note_changes(run, result["changes"])
            tool["files"] = [c["path"] for c in result["changes"]][:50]
            if name in code_rules.EDIT_TOOLS:
                first = result["changes"][0]
                if first["after"] is not None and (first["before"] is not None or not first["existed"]):
                    tool["diff"] = code_store.diff(code_store.visible(first["before"] or ""), code_store.visible(first["after"]), 200)
        tool.update(status="ok" if result["ok"] else "error", result=clip_result(result["text"]))
        code = result["meta"].get("exit_code")
        if isinstance(code, int) and not isinstance(code, bool):
            tool["exit_code"] = code
        self._show_tool(mid, tool)
        return _well_formed(result["text"])

    async def _by_rules(self, run: _Run, name: str, args: dict, path: str = "", again: bool = False) -> AdminVerdict:
        """What the admin rules say about a call. They refuse it when they cannot be checked."""
        # The folder by the name that programd gets, too: it can be a link, and the rules look where it leads now.
        folder = self._row(run)["folder"] or "."
        return await code_admin.check_tool(self.ctx, run.info, self._program(run.program_id), name, args, folder, path, again)

    async def _ask_by_rule(self, run: _Run, program: dict, row: dict, tool: dict, args: dict, rule: AdminVerdict,
                           mid: int | None = None) -> tuple[str, int]:
        """A card that only an admin rule wants, for what is no file and no command. ``args``: whole, so that the card says how much
        of them it leaves out. ``mid``: of its message, when it was asked about before. (answer, number of the message)"""
        for old in ("approval_id", "approved"):
            tool.pop(old, None)
        tool.update(rule={"text": rule.text}, status="awaiting_approval")
        if mid is None:
            mid = self._say(run.session_id, "tool", "tool", tool=tool)
        answer = await self._approve(run, program, row, tool["name"], args, "", code_rules.Verdict("ask"), mid, tool)
        if answer == "approved":
            tool.update(status="running", approved=True)
            self._show_tool(mid, tool)
            self._set(run.session_id, status="working", detail="thinking")
        return answer, mid

    def _note_changes(self, run: _Run, changes: list[dict]) -> None:
        red = self._red(run.program_id)
        left_out = code_store.note_changes(self.db, run.session_id, [{**c, "path": red.text(c["path"])} for c in changes])
        if left_out:
            self._say(run.session_id, "system", "notice", "%d changed files are not in the list of changes: it is full." % left_out)
        self.ctx.events.publish("code.changes", {"program_id": run.program_id, "session_id": run.session_id})

    def _secrets(self, program_id: int) -> team_tools.Secrets:
        """What must not be kept or sent to a model. No command gets these, but a file may hold one of them."""
        return team_tools.secrets_of(self.db, program_id)

    def _masked(self, program_id: int, result: dict) -> dict:
        red, secrets = self._red(program_id), self._secrets(program_id)
        if not secrets and not red:
            return result
        # Two nets: the first one knows more forms and more secrets, and says which one it was. The second one also takes out
        # ordinary values of variables, and everything next to a cut.
        hide = lambda text: text if text is None else team_tools.mask_whole(red.whole.text(text), secrets)      # noqa: E731
        whole, text, at = team_tools.mask_whole(red.text(result["text"]), secrets), "", 0
        for line in _LONG_LINE.finditer(whole):
            # Right after a cut of the whole answer, the line can begin in the middle of a value: then the two stay together.
            start = at if team_tools.ends_in_cut(whole[at:line.start()]) else line.start()
            text += team_tools.mask(whole[at:start], secrets) + team_tools.mask(whole[start:line.end()], secrets)
            at = line.end()
        return {**result, "text": text + team_tools.mask(whole[at:], secrets),
                "changes": [{**c, "before": hide(c["before"]), "after": hide(c["after"])} for c in result["changes"]]}

    # -- files that run later -----------------------------------------------------------------------
    def _note_later(self, run: _Run, program: dict, meta: dict) -> None:
        """A command changed some: say so at once, and keep them for the next card about the network."""
        state = code_store.watch(self.db, program["id"])
        if (now := code_store.watch_answered(state, meta.get("watch"))) != state:
            code_store.set_setting(self.db, program, watch=now)
        found = [_well_formed(p) for p in meta.get("later") or [] if isinstance(p, str)]         # a name need not be UTF-8
        known = code_store.later(self.db, program["id"])
        fresh = [p for p in found if p not in known]
        if fresh:
            code_store.set_setting(self.db, program, later=(known + fresh)[:MAX_LATER])
            names = ", ".join(_home_path(p) for p in fresh[:10]) + (" and %d more" % (len(fresh) - 10) if len(fresh) > 10 else "")
            self._say(run.session_id, "system", "notice", "Changed, and run or read by other tools later: %s. You are reminded of this before the next "
                                                          "command gets network access." % names)

    async def _look_later(self, run: _Run, program: dict, shown: list[list[str]] | None = None) -> tuple[list[str], list[str], list[list[str]], str, str]:
        """(those that changed since the user last allowed the network, the addresses in those that are settings of git, what
        to say once the user has seen these, which start of the tools has looked, why the command must not run). ``shown``: the third one of these, from the card
        that the user has just approved: pairs of a path and its version, so that a later change of the same file counts."""
        send = {"known": shown or [], "about": code_store.later(self.db, program["id"]), "all": False}
        for _ in range(2):
            got = await self.ctx.programd.code(program["slug"], "code-%d-later" % run.session_id, "later", send, 90)
            if got["ok"]:
                self._note_later(run, program, got["meta"])
            # The tools have started anew since a command whose answer never came: then all addresses have to be seen.
            if send["all"] or code_store.watch(self.db, program["id"]) != code_store.LOST:
                break
            send["all"] = True
        if not got["ok"]:
            return [], [], [], "", NOT_CHECKED + " " + got["text"]
        meta = got["meta"]
        pairs = [[p, v] for p, v in zip(meta.get("later") or [], meta.get("later_versions") or []) if isinstance(p, str) and isinstance(v, str)]
        addresses = [code_store.visible(team_tools.mask_whole(self._red(program["id"]).text(_well_formed(a)), self._secrets(program["id"])))[:600] for a in got["meta"].get("addresses") or [] if isinstance(a, str)]
        # Only a clear yes counts: an answer that is missing does not mean that everything was looked at.
        why = ""
        instance = meta.get("watch")
        if not isinstance(instance, str) or not re.fullmatch(r"\w{1,64}", instance):
            instance, why = "", NOT_CHECKED
        if meta.get("later_partial") is not False:
            what = meta.get("later_problem")
            why = NOT_CHECKED + (IN_THE_WAY % code_store.visible(_well_formed(what))[:300] if isinstance(what, str) and what else "")
        listed = code_store.later(self.db, program["id"])
        # The list is kept up to a limit. What is not on it is not on the card either, so nobody has seen it.
        return listed, addresses[:25], [pair for pair in pairs if _well_formed(pair[0]) in listed], instance, why

    @staticmethod
    def _shown_args(args: dict) -> dict:
        return {k: compact.clip_text(code_store.visible(v), CARD_TEXT + 1000, "characters not shown") if isinstance(v, str) else v for k, v in args.items()
                if isinstance(v, (str, int, float, bool))}

    async def _judge(self, run: _Run, program: dict, row: dict, name: str, args: dict) -> tuple[code_rules.Verdict, str, str]:
        """(verdict, the real path, what is wrong with the call)"""
        rules = code_store.get_rules(self.db, program["id"])
        path, command, none = "", "", code_rules.Verdict("deny")
        folder = posixpath.normpath(row["folder"] or ".")
        if name == code_rules.COMMAND:
            folder = run.folder or folder           # where it really is, for links
            command = args["command"]
            if not command.strip():
                return none, "", "command is empty."
            if len(command) > MAX_COMMAND:
                return none, "", "This command is too long to be checked. Write a script file and run that."
            if _HIDDEN.search(command):
                return none, "", HIDDEN_IN_COMMAND
            if code_store.UNSEEN_OR_RETURN.search(command):
                return none, "", "This command contains invisible or control characters. Write it without them."
        else:
            if len(args.get("content") or "") > MAX_WRITE or len(args.get("new") or "") > MAX_WRITE:
                return none, "", "This text is too long for one call. Write it in parts."
            # Not filled in again, as in the chat: the value would be in a file of the project, where a command can read it.
            if name in code_rules.EDIT_TOOLS and any(_HIDDEN.search(args.get(key) or "") for key in ("content", "old", "new")):
                return none, "", HIDDEN_IN_FILE
            where = await self.ctx.programd.code(program["slug"], "code-%d-where" % run.session_id, "where",
                                                 {"path": args.get("path"), "folder": row["folder"]})
            path = where["meta"].get("path")
            if not where["ok"] or not isinstance(path, str):
                return none, "", where["text"] or "The path could not be checked."
            if isinstance(where["meta"].get("folder"), str):
                folder = where["meta"]["folder"]        # as real as the path, so that rules from the project folder on fit
        verdict = code_rules.judge(
            name, rules=rules, ask_mode=(program.get("approval_mode") or "auto") == "ask", plan=row["mode"] == "plan", path=path,
            folder=folder, command=command, network=args.get("network") is True, can_cut=run.can_cut,
            wide=args.get("outside_folder") is True, home=run.home)
        return verdict, path, NOWHERE if verdict.nowhere else ""

    async def _carry_out(self, run: _Run, program: dict, row: dict, name: str, args: dict, path: str,
                         verdict: code_rules.Verdict, seen_by: str = "") -> dict:
        """``seen_by``: the start of the program's tools that looked after the approval. Only that one runs a command with network."""
        op = {"read_file": "read", "list_files": "list", "find_files": "glob", "search": "grep", "edit_file": "edit",
              "write_file": "write", code_rules.COMMAND: "exec"}[name]
        send = {**args, "folder": row["folder"], "private": verdict.private, "approved": verdict.effect == "ask"}
        timeout = 60.0
        rules = code_rules.read_rules(code_store.get_rules(self.db, program["id"])) if op in ("glob", "grep") else []
        send["read_rules"] = rules
        if op != "exec":
            send["expected"] = path             # what was judged, and shown on the card, is what is touched
        else:
            seconds = max(1, min(args.get("timeout_s") or code_tools.TIMEOUT_DEFAULT, code_tools.TIMEOUT_MAX))
            send.update(timeout_s=seconds, network=verdict.outside, wide=verdict.wide)
            timeout = seconds + 150.0           # it looks through the home folder before and after
            state = code_store.watch(self.db, program["id"])
            if verdict.outside:
                send["watch"] = seen_by         # a later start of the tools knows nothing of what changed before it
            code_store.set_setting(self.db, program, watch=code_store.watch_sent(state))
        call_id = "code-%d-%s" % (run.session_id, uuid.uuid4().hex)
        asked = asyncio.ensure_future(self.ctx.programd.code(program["slug"], call_id, op, send, timeout))
        try:
            result = self._masked(program["id"], await asyncio.shield(asked))
            return {**result, "text": result["text"] + "\n" + SKIPPED} if rules and result["ok"] else result
        except asyncio.CancelledError:
            # Stopped: the command behind it has to end too.
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(self.ctx.programd.cancel(program["slug"], call_id)), 5)
            # And what it changed until then belongs in the list of changes.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({asked}, timeout=RESULT_WAIT_S)
            if not asked.done():
                asked.cancel()
            elif not asked.cancelled() and asked.exception() is None:
                late = self._masked(program["id"], asked.result())
                if late["changes"]:
                    self._note_changes(run, late["changes"])
                self._note_later(run, program, late["meta"])
            raise

    async def _explore(self, run: _Run, row: dict, task: str, tool: dict, mid: int | None) -> str:
        """A helper with its own conversation that only reads and searches. Nothing of it is kept but the card. ``mid``: of
        that card, when there is one already, because a rule wanted to ask."""
        client = self._client(row)[0]
        full = False
        program = self._program(run.program_id)
        red = self._red(run.program_id)
        history: list[dict] = [{"role": "user", "content": red.text(task)}]
        tool["steps"] = []
        if mid is None:
            mid = self._say(run.session_id, "tool", "tool", tool=tool)
        else:
            self._show_tool(mid, tool)
        system = code_tools.HELPER_PROMPT + self.ctx.admin.rules.prompt(run.program_id)
        allowed = {t["function"]["name"] for t in code_tools.HELPER_TOOLS}
        answer, ok = "", False
        try:
            for step in range(HELPER_STEPS + 1):
                await self._gate(run)
                last = step == HELPER_STEPS
                if last:
                    history.append({"role": "user", "content": "That was the last look. Answer now with what you have found."})
                row = self._row(run)                # checked each time, as for the agent itself
                red = self._red(run.program_id)     # so is this: a secret may have been stored since
                history = [secret_guard.clean_message(msg, red) for msg in history]
                client, model, key, size = self._client(row)
                await self._model_allowed(run, row, client, model, system, history, code_tools.HELPER_TOOLS)
                self._set(run.session_id, status="working", detail="a helper is looking around")
                history, _ = await self._shrink(run, client, model, key, size, system, history, code_tools.HELPER_TOOLS, full)
                result = await self._ask(run, client, model, key, system, history, code_tools.HELPER_TOOLS)
                full = (result.finish_reason or "").lower() == FINISH_CONTEXT
                if full:
                    self._too_full(client, key, size, system, history, code_tools.HELPER_TOOLS)
                calls = self._calls(result)
                if not calls or last:
                    answer, ok = (result.content or "").strip(), bool((result.content or "").strip())
                    break
                history.append(secret_guard.clean_message(self._turn(result, calls), red))
                for call in calls:
                    name, args = call["name"], call["args"]
                    text = call["error"] or ("" if name in allowed else "You only have: %s." % ", ".join(sorted(allowed)))
                    text = text or code_tools.check_args(name, args)
                    if not text:
                        verdict, path, text = await self._judge(run, program, row, name, args)
                        # Nobody is asked on behalf of a helper: what needs a card, the agent has to do itself.
                        text = text or ("" if verdict.effect == "allow" else RULED_OUT)
                        if not text:
                            rule = await self._by_rules(run, name, args, path)
                            text = HELPER_ASKS if rule.action == ASK else rule.text
                    if not text:
                        tool["steps"] = (tool["steps"] + ["%s %s" % (name, code_tools.summary(name, red.value(args)))])[-HELPER_STEPS * 2:]
                        self._show_tool(mid, tool)
                        text = (await self._carry_out(run, program, row, name, args, path, verdict))["text"]
                    history.append({"role": "tool", "tool_call_id": call["id"], "content": red.text(_well_formed(text)) or "(no output)"})
        except _Halted as exc:
            tool.update(status="denied", result=str(exc))
            self._show_tool(mid, tool)
            raise
        except LLMError as exc:
            answer = "The helper could not finish: %s" % explain_error(exc, client.cfg, row["model"] or "")
        answer = self._red(run.program_id).text(_well_formed(answer)) or "The helper came back without an answer."
        tool.update(status="ok" if ok else "error", result=clip_result(answer))
        self._show_tool(mid, tool)
        return answer

    # -- approvals ----------------------------------------------------------------------------------
    async def _approve(self, run: _Run, program: dict, row: dict, name: str, args: dict, path: str, verdict: code_rules.Verdict,
                       mid: int, tool: dict, plain: bool) -> str:
        """``args`` are without secrets. ``plain``: nothing was taken out of them. Otherwise a command has no "always allow": the
        rule would either keep the secret or never fit."""
        always = verdict.always and (plain or name != code_rules.COMMAND)
        provider = self.db.one("SELECT name FROM providers WHERE id=?", (row["provider_id"],)) or {}
        shown = self._shown_args(args)
        if path:
            shown["path"] = "~/" + code_store.visible(path)     # where it really is, not what the model called it
        always = verdict.always and not tool.get("rule")        # an admin rule asks each time
        shown["_code"] = {"session_id": run.session_id, "message_id": mid, "title": row["title"] or "", "model": row["model"] or "",
                          "provider": provider.get("name") or "", "reason": verdict.reason, "outside": verdict.outside,
                          "always": always, "resource": args.get("command") or path, "wide": verdict.wide, "private": verdict.private,
                          "unseen": tool.get("unseen", ""), "later": tool.get("later", []), "addresses": tool.get("addresses", []), "lost": tool.get("lost", False),
                          "rule": tool.get("rule"),
                          "cut": any(isinstance(v, str) and len(code_store.visible(v)) > CARD_TEXT + 1000 for v in args.values())}
        shown = self._red(program["id"]).value(shown)       # a path, a name
        aid = self.db.x("INSERT INTO approvals(program_id, message_id, tool, args, status, created_at) VALUES(?,NULL,?,?,'pending',?)",
                        (program["id"], TOOL_PREFIX + name, dumps(shown), now_iso()))
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        run.approval = (aid, future)
        self._publish_approval(aid, "created")          # first, so that the card can show all of it when its buttons appear
        tool["approval_id"], tool["always"] = aid, always
        self._show_tool(mid, tool)
        self._set(run.session_id, status="waiting_approval", detail=code_tools.summary(name, args))
        try:
            return await asyncio.wait_for(future, APPROVAL_TTL_S)
        except asyncio.TimeoutError:
            return "expired"
        finally:
            run.approval = None
            if self.db.x("UPDATE approvals SET status='expired' WHERE id=? AND status='pending'", (aid,)):
                self._publish_approval(aid, "resolved")

    def _publish_approval(self, approval_id: int, what: str) -> None:
        row = self.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if row is not None:
            self.ctx.events.publish("approval." + what, {"approval": serialize.approval(row)})

    @staticmethod
    def owns(row: dict) -> bool:
        return str(row.get("tool") or "").startswith(TOOL_PREFIX)

    def resolve(self, row: dict, decision: str, always: bool) -> None:
        run = self.runs.get(row["program_id"])
        if run is None or run.approval is None or run.approval[0] != row["id"] or run.approval[1].done():
            self.db.x("UPDATE approvals SET status='expired' WHERE id=?", (row["id"],))
            self._publish_approval(row["id"], "resolved")
            raise ApiError(409, "This approval is no longer needed; the run has ended.")
        about = serialize.loads(row["args"], {}).get("_code") or {}
        if always and decision == "approve":
            if not about.get("always"):
                raise ApiError(403, "\"Always allow\" is not possible for this. Approve it this once.")
            resource = str(about.get("resource") or "")
            if row["tool"] == TOOL_PREFIX + code_rules.COMMAND and (_HIDDEN.search(resource) or self._red(row["program_id"]).text(resource) != resource):
                raise ApiError(403, "This command contains a stored secret, so it cannot be kept as a rule. Approve it this once.")
            self._add_rule(row, resource)
        status = "approved" if decision == "approve" else "denied"
        self.db.x("UPDATE approvals SET status=? WHERE id=?", (status, row["id"]))
        self.ctx.audit.log("user", "approval." + decision, {"approval_id": row["id"], "program_id": row["program_id"], "tool": row["tool"],
                                                            "session": run.session_id, "always": bool(always)})
        self._publish_approval(row["id"], "resolved")
        run.approval[1].set_result(status)

    def _add_rule(self, row: dict, resource: str) -> None:
        """Always allow: this command, or all editing (but for files that run later). Only a rule asks about reading."""
        name = row["tool"][len(TOOL_PREFIX):]
        if name == code_rules.COMMAND:
            rule = {"action": "shell", "pattern": code_rules.exact(resource), "effect": "allow"}
        else:
            rule = {"action": "edit", "pattern": "*", "effect": "allow"}
        rules = code_store.get_rules(self.db, row["program_id"])
        if rule in rules:
            return
        if len(rules) >= code_rules.MAX_RULES or len(rule["pattern"]) > code_rules.MAX_PATTERN:
            raise ApiError(409, "This cannot be kept as a rule (too long, or too many rules). Approve it this once.")
        # In front, so that the user's own rules, which come later, still count more.
        code_store.set_rules(self.db, self._program(row["program_id"]), [rule, *rules])

    # -- files for the viewer and the editor ------------------------------------------------------------------
    async def save_file(self, program: dict, path: str, text: str, version: str | None) -> dict:
        """What the user wrote. ``version``: of the file they opened; None for a new one."""
        got = await self.ctx.programd.code(program["slug"], "code-save-" + uuid.uuid4().hex, "save", {"path": path, "content": text, "version": version})
        if got["meta"].get("conflict") is True:
            raise ApiError(409, "This file was changed by somebody else since you opened it, for example by the agent.", code="changed")
        if not got["ok"]:
            raise ApiError(503 if got["meta"].get("error") == "unreachable" else 400, got["text"] or "The file could not be saved.")
        self.ctx.audit.log("user", "code.save", {"slug": program["slug"], "path": path[:300]})
        return {"path": path, "version": str(got["meta"].get("version") or ""), "size": len(text.encode("utf-8"))}

    async def read_file(self, slug: str, path: str, limit: int = VIEW_MAX) -> dict | None:
        """``{"path", "text", "size", "binary", "truncated", "version"}``; None when there is no such file. ``version``
        is None when it cannot be edited here: it would not be the same file after saving it unchanged."""
        data = bytearray()
        try:
            async with self.ctx.programd.open_file(slug, path) as stream:
                async for chunk in stream.chunks():
                    data += chunk
                    if len(data) > limit:
                        break
                size = stream.size if stream.size is not None else len(data)
        except ProgramdError as exc:
            if exc.status in (400, 403, 404):
                return None
            raise ApiError(exc.status if exc.status in (503, 504) else 502, exc.message)
        raw = bytes(data[:limit])
        binary = b"\x00" in raw
        text = "" if binary else raw.decode("utf-8", "replace")
        whole = not binary and len(data) <= limit and text.encode("utf-8") == raw
        return {"path": path, "text": text, "size": size, "binary": binary, "truncated": len(data) > limit,
                "version": hashlib.sha256(raw).hexdigest() if whole else None}
