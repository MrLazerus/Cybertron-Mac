"""The admin power features (SPEC section 13): flight recorder, snapshots, rules, model scorecards, triggers,
machines, phones and role suggestions.

``ctx.admin`` holds one object per feature and is the only thing the rest of the server talks to. The runtime
calls it at fixed places; a feature never reaches into a run by itself:

* ``note``            something has happened (a fact for the flight recorder). Never raises, never waits.
* ``before_model``    may this model call be made?
* ``before_tool``     may this tool call be made? Decided by fixed checks, never by a model.
* ``before_execute``  the last moment before a tool call runs: the automatic snapshot is taken here.
* ``run_ended``       a run is over.

The two questions fail closed: when a check itself breaks, the call is refused. Everything else fails open,
because a broken log must not stop a program.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Coroutine, NamedTuple

from ..api_util import maintenance
from .redact import Redactor

log = logging.getLogger("cybertron.admin")

BLOCK, ASK = "block", "ask"
CHECK_FAILED = "Not done: Cybertron could not check this call against your rules, so it was not allowed."


class Verdict(NamedTuple):
    """``action``: "" (go on), "ask" (an approval card, whatever the program's approval mode) or "block".
    ``text``: why, in plain words; the user and the model both read it. ``rule``: for the record."""
    action: str = ""
    text: str = ""
    rule: dict | None = None


GO = Verdict()


def strictest(verdicts: list[Verdict]) -> Verdict:
    """A block beats a question, and a question beats nothing. All the reasons to ask are shown together."""
    for verdict in verdicts:
        if verdict.action == BLOCK:
            return verdict
    asks = [v for v in verdicts if v.action == ASK]
    if not asks:
        return GO
    return Verdict(ASK, "\n".join(dict.fromkeys(v.text for v in asks if v.text)), asks[0].rule)


class Feature:
    """One admin feature. ``SCHEMA`` is run on every start, so it may only hold CREATE ... IF NOT EXISTS: an older
    version must still work on the database."""

    name = ""
    SCHEMA = ""

    def __init__(self, admin: "Admin"):
        self.admin = admin
        self.ctx = admin.ctx
        self.db = admin.ctx.db
        if self.SCHEMA:
            for statement in self.SCHEMA.split(";"):
                if statement.strip():
                    self.db.x(statement)

    def routes(self, router: Any) -> None:
        """Add the routes, all below /api/admin/, so that auth_middleware covers them."""

    async def start(self) -> None:
        """After the runtime has started. An upgrade may be going on: see ``Admin.may_start``."""

    async def close(self) -> None:
        """Before the runtime ends."""

    def program_deleted(self, program_id: int, slug: str) -> None:
        """Remove what belongs to this program. Its number can be given to a new program later."""

    def secrets(self) -> list[str]:
        """Secret values this feature keeps, so that the flight recorder can hide them."""
        return []


class Admin:
    """``ctx.admin``."""

    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.closing = False
        self._tasks: set[asyncio.Task] = set()
        self.redactor = Redactor(ctx.db, self._feature_secrets, lambda: getattr(ctx, "guard", None))
        self.features: list[Feature] = []
        from . import devices, machines, phones, recorder, rules, scorecards, snapshots, suggestions, syslog, triggers

        self.syslog = self._add(syslog.Syslog(self))            # before the recorder, which hands its events on
        self.recorder = self._add(recorder.Recorder(self))
        self.snapshots = self._add(snapshots.Snapshots(self))
        self.rules = self._add(rules.Rules(self))
        self.scorecards = self._add(scorecards.Scorecards(self))
        self.devices = self._add(devices.Devices(self))         # pairing and the encrypted listener
        self.machines = self._add(machines.Machines(self))
        self.phones = self._add(phones.Phones(self))
        self.triggers = self._add(triggers.Triggers(self))
        self.suggestions = self._add(suggestions.Suggestions(self))
        audit = getattr(ctx, "audit", None)
        if audit is not None:
            audit.listener = self._audited

    def _add(self, feature: Any) -> Any:
        self.features.append(feature)
        return feature

    def _feature_secrets(self) -> list[str]:
        found: list[str] = []
        for feature in self.features:
            found += feature.secrets()
        return found

    # -- life ------------------------------------------------------------------------------------
    def setup_routes(self, app: Any) -> None:
        for feature in self.features:
            feature.routes(app.router)

    async def start(self) -> None:
        for feature in self.features:
            try:
                await feature.start()
            except Exception:
                log.exception("%s could not start", feature.name)

    async def close(self) -> None:
        self.maintenance_over()
        self.closing = True
        for feature in reversed(self.features):
            try:
                await feature.close()
            except Exception:
                log.exception("%s could not be closed", feature.name)
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def spawn(self, job: Coroutine, name: str) -> asyncio.Task:
        """A task that is kept until it ends, whose error is logged, and that close() cancels."""
        task = asyncio.get_running_loop().create_task(job, name="cybertron-admin-" + name)
        self._tasks.add(task)

        def done(ended: asyncio.Task) -> None:
            self._tasks.discard(ended)
            if not ended.cancelled() and ended.exception() is not None:
                log.error("%s ended with an error", name, exc_info=ended.exception())
        task.add_done_callback(done)
        return task

    def may_start(self) -> str:
        """Why no new work may start now; "" when it may."""
        if self.closing:
            return "Cybertron is stopping."
        if getattr(self.ctx.runtime, "kill", False):
            return "The kill switch is on."
        updates = getattr(self.ctx, "updates", None)
        return (updates.hold() if updates is not None else "") or maintenance(self.ctx)

    def may_write(self) -> bool:
        """False while an upgrade works on the database: what is written then can be lost. And while storage.py copies
        it: a write would end that."""
        return not self.closing and not self.frozen() and not maintenance(self.ctx)

    def frozen(self) -> bool:
        """An upgrade works on the database."""
        updates = getattr(self.ctx, "updates", None)
        return updates is not None and updates.frozen()

    async def after_maintenance(self) -> None:
        """Wait until storage.py has copied the database. For work that is under way and has a result to store."""
        while maintenance(self.ctx) and not self.closing:
            await asyncio.sleep(0.2)

    def maintenance_over(self) -> None:
        """Called by storage.py when everything may be written again."""
        self.recorder.write_held()

    def busy(self) -> str:
        """Why storage.py should not copy the database now, in words for the page; "" when it may."""
        return "The files of a program are being put back to a snapshot. Try again when that has finished." if self.snapshots.restoring() else ""

    def log(self, actor: str, action: str, detail: Any = "") -> None:
        """Every change of a setting goes through here: into the audit log, and from there to the recorder."""
        self.ctx.audit.log(actor, action, detail)

    def program_deleted(self, program_id: int, slug: str) -> None:
        for feature in self.features:
            try:
                feature.program_deleted(program_id, slug)
            except Exception:
                log.exception("%s: removing the data of program %s failed", feature.name, program_id)

    # -- facts -----------------------------------------------------------------------------------
    def _audited(self, actor: str, action: str, detail: Any, at: str) -> None:
        self.recorder.audited(actor, action, detail, at)

    def note(self, kind: str, **facts: Any) -> None:
        """See recorder.Recorder.note for the kinds and their facts. A run of the Code tab has a text as its number
        (code_admin.py). The recorder keeps no timeline of it, only what a rule has blocked."""
        known = {**facts, "run_id": None, "code_run": facts["run_id"]} if isinstance(facts.get("run_id"), str) else facts
        if known is facts or kind != "model_call":
            try:
                self.recorder.note(kind, **known)
            except Exception:
                log.exception("the flight recorder could not note %s", kind)
        if kind == "model_call":
            self._tell(self.rules, "model_called", facts)       # a cost rule counts, also while nothing is recorded
        if kind == "run_started" and facts.get("task"):
            self._tell(self._feature(facts["task"].get("feature")), "task_started", facts["task"], facts["run_id"])

    def _feature(self, name: Any) -> Any:
        return next((feature for feature in self.features if feature.name == name), None)

    def _tell(self, feature: Any, what: str, *args: Any) -> None:
        hook = getattr(feature, what, None)
        if hook is not None:
            try:
                hook(*args)
            except Exception:
                log.exception("%s: %s failed", getattr(feature, "name", "?"), what)

    def task_dropped(self, task: dict) -> None:
        """Work that a feature had queued with ``Runtime.submit(task=...)`` will not be done."""
        self._tell(self._feature(task.get("feature")), "task_dropped", task)

    def model_approved(self, run: dict, verdict: Verdict) -> None:
        """The user let a run go on that a rule had stopped before a model call."""
        self._tell(self.rules, "model_approved", run, verdict)

    def run_ended(self, run: dict) -> None:
        """``run``: {"run_id", "program_id", "source", "task", "outcome", "error"}."""
        for feature in self.features:
            self._tell(feature, "run_ended", run)

    def code_run_ended(self, run: dict) -> None:
        """A run of the Code tab is over. Only the rules count anything for it."""
        self._tell(self.rules, "run_ended", run)

    # -- questions -------------------------------------------------------------------------------
    async def before_model(self, program: dict, run: dict, provider: Any, model: str, tokens: Callable[[], int]) -> Verdict:
        """``tokens()``: the estimated size of the request. Costly, so only asked for when a rule needs it."""
        try:
            return await self.rules.before_model(program, run, provider, model, tokens)
        except Exception:
            log.exception("checking a model call failed")
            return Verdict(BLOCK, CHECK_FAILED)

    async def before_tool(self, program: dict, run: dict, name: str, args: dict, mcp: Any = None) -> Verdict:
        """``run``: {"run_id", "program_id", "source", "task"}; ``mcp``: the mcp.ToolRef of an MCP tool. From the Code tab
        also ``request``, what the user wrote last, and ``again``: it was checked before, and the user has said yes."""
        try:
            return strictest([await self.rules.before_tool(program, run, name, args, mcp),
                              await self.triggers.before_tool(program, run, name, args, mcp),
                              self.machines.before_tool(program, run, name, args, mcp)])
        except Exception:
            log.exception("checking a tool call failed")
            return Verdict(BLOCK, CHECK_FAILED)

    async def before_execute(self, program: dict, run: dict, name: str, args: dict, mcp: Any = None) -> str:
        """Called when nothing stands in the way any more. Returns a text for the chat when no snapshot could be
        made, or "" ."""
        try:
            return await self.snapshots.before_execute(program, run, name, args, mcp)
        except Exception:
            log.exception("the automatic snapshot failed")
            return "No automatic snapshot could be made before this step."
