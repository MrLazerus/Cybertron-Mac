"""The flight recorder (SPEC section 13.1): what every run did, step by step, to look at afterwards.

It only ever writes down facts that the runtime and the audit log hand over, and reads them again. Nothing here can
start, repeat or change anything, so a replay cannot either. Secret values are hidden before a row is written.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .. import serialize
from ..api_util import ApiError, as_bool, as_int, get_ctx, json_response, maintenance, path_int, query_int, query_text, read_json
from . import Feature, prices
from .redact import clip

log = logging.getLogger("cybertron.admin.recorder")

DETAIL_CHARS = 6000             # of one event, after secrets were hidden
TEXT_CHARS = 1500               # of a result or an answer inside it
TITLE_CHARS = 240
DEFAULTS = {"on": True, "days": 30, "max_mb": 200}
LIMITS = {"days": (1, 365), "max_mb": (10, 2000)}
MAX_ROWS = 500_000
PRUNE_EVERY = 200               # events
PRUNE_BATCH = 1000
PAGE_EVENTS = 500
CHAIN_EVENTS = 3000
MAX_HELD = 2000                 # events kept in memory while storage.py copies the database; no program works then
ROW_COST = 200                  # bytes of a row besides its texts, roughly

SECURITY = ("auth.", "security.", "grid.kill", "approval.", "rules.", "devices.", "phones.", "machines.", "syslog.", "recorder.", "secrets.",
            "desktop.control", "program.access", "program.local_network", "mcp.tool")
RUN_KINDS = ("run_started", "run_ended", "model_call", "tool", "file", "approval", "question", "answer")
PROBLEMS = ("error", "denied", "expired", "interrupted", "max_steps", "failed", "cancelled")


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def tokens_of(facts: dict) -> tuple[int, int, bool]:
    """(tokens in, tokens out, are they an estimate) of a model call: some servers do not say how many there were."""
    usage = facts.get("usage") or {}
    tokens_in, tokens_out = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
    if tokens_in or tokens_out or facts.get("status") != "ok":
        return tokens_in, tokens_out, False
    return _count(facts.get("estimate")), int(len(str(facts.get("content") or "")) / 3.5) + 1, True


def _line(text: Any, limit: int = TITLE_CHARS) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _cut(text: Any, limit: int = TEXT_CHARS) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "… (%d more characters)" % (len(text) - limit)


def _task_text(task: Any) -> str:
    return {"triggers": " by a trigger", "machines": " as a job"}.get((task or {}).get("feature"), "")


def describe(kind: str, facts: dict) -> tuple[str, str, str, dict]:
    """(kind, title, status, detail) of one event. Secrets in the facts are hidden already."""
    name = str(facts.get("name") or "")
    rule = (facts.get("rule") or {}).get("text") if isinstance(facts.get("rule"), dict) else facts.get("rule")
    if kind == "run_started":
        source = facts.get("source") or "user"
        return kind, "Run started%s" % (_task_text(facts.get("task")) or {
            "user": " by a message from you", "routine": " by a routine", "team": " by another program"}.get(source, "")), "", {"source": source}
    if kind == "run_ended":
        outcome = str(facts.get("outcome") or "")
        words = {"done": "Run finished", "stopped": "Run stopped", "error": "Run failed", "interrupted": "Run cut off by a restart",
                 "max_steps": "Run stopped at its step limit"}
        detail = {key: facts[key] for key in ("error", "reason") if facts.get(key)}
        return kind, words.get(outcome, "Run ended"), outcome, detail
    if kind == "model_call":
        what = "Condensed the conversation" if facts.get("purpose") == "condense" else (
            "Checked against the AI check" if facts.get("purpose") == "check" else "Asked the model")
        return kind, "%s (%s)" % (what, facts.get("model") or "no name"), facts.get("status") or "", {
            "provider": facts.get("provider"), "model": facts.get("model"), "purpose": facts.get("purpose"),
            "said": _cut(facts.get("content")), "called": [str(t) for t in facts.get("tools") or []][:40],
            **({"error": _cut(facts["error"])} if facts.get("error") else {})}
    if kind in ("tool", "approval"):
        args = facts.get("args") if isinstance(facts.get("args"), dict) else {}
        main = next((str(args[k]) for k in ("command", "url", "path", "query", "text", "name", "model") if args.get(k)), "")
        detail = {"name": name, "args": args, **({"rule": rule} if rule else {})}
        if kind == "approval":
            words = {"pending": "Asked you to approve", "approved": "You approved", "denied": "You denied", "expired": "Nobody answered about",
                     "cancelled": "No longer needed:"}
            return kind, _line("%s %s" % (words.get(facts.get("status"), "Approval of"), "going on with this run" if name == "model_call"
                                          else "%s: %s" % (name, main) if main else name)), facts.get("status") or "", {
                **detail, "approval_id": facts.get("approval_id")}
        detail.update(result=_cut(facts.get("result")), ran=bool(facts.get("ran")))
        if name in ("file_write", "file_edit") and facts.get("ran") and facts.get("status") == "ok":
            detail["file"] = {"path": args.get("path"), "change": "written" if name == "file_write" else "edited"}
            return "file", _line("%s %s" % ("Wrote" if name == "file_write" else "Edited", args.get("path"))), "ok", detail
        if name in ("shell_exec", "shell_background") and facts.get("ran"):
            detail["may_change_files"] = True       # which ones cannot be known from the command
        return kind, _line("%s%s" % (name, ": " + main if main else "")), facts.get("status") or "", detail
    if kind in ("question", "answer"):
        text = facts.get("text")
        if kind == "answer" and facts.get("what") == "nobody":
            return kind, "Nobody answered", "expired", {"text": _cut(text)}
        return kind, _line(("Asked you: %s" if kind == "question" else "You answered: %s") % text), "", {"text": _cut(text)}
    detail = {key: value for key, value in facts.items() if key not in ("run_id", "program_id", "ms", "text", "what", "status")}
    return kind, _line(facts.get("text") or kind), facts.get("status") or ("failed" if facts.get("what") == "failed" else ""), {
        **detail, "what": facts.get("what")}


class Recorder(Feature):
    name = "recorder"
    SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_events(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, run_id INTEGER, program_id INTEGER, kind TEXT,
    category TEXT, actor TEXT, title TEXT, status TEXT, ms INTEGER, tokens_in INTEGER, tokens_out INTEGER, cost REAL, detail TEXT,
    size INTEGER);
CREATE INDEX IF NOT EXISTS idx_admin_events_run ON admin_events(run_id, id);
CREATE INDEX IF NOT EXISTS idx_admin_events_program ON admin_events(program_id, id);
CREATE INDEX IF NOT EXISTS idx_admin_events_at ON admin_events(at)"""

    def __init__(self, admin: Any):
        super().__init__(admin)
        self._since_prune = 0
        self._totals: list[int] | None = None          # events and their size; None: not counted yet
        self._told: dict[Any, float] = {}
        self._settings: dict | None = None
        self._held: list[tuple[Callable, tuple]] = []

    # -- settings --------------------------------------------------------------------------------
    def settings(self) -> dict:
        if self._settings is None:
            try:
                stored = json.loads(self.db.get_setting("admin_recorder") or "{}")
            except ValueError:
                stored = {}
            out = dict(DEFAULTS)
            if isinstance(stored, dict):
                out["on"] = bool(stored.get("on", True))
                for key, (low, high) in LIMITS.items():
                    if isinstance(stored.get(key), int):
                        out[key] = max(low, min(high, stored[key]))
            self._settings = out
        return self._settings

    # -- writing ---------------------------------------------------------------------------------
    def note(self, kind: str, **facts: Any) -> None:
        if not self._hold(self._note, kind, facts, serialize.now_iso()):
            self._note(kind, facts)

    def _hold(self, write: Callable, *args: Any) -> bool:
        if not maintenance(self.ctx):
            return False
        if len(self._held) < MAX_HELD:
            self._held.append((write, args))
        else:
            log.warning("an event was not recorded: there are too many while the database is being copied")
        return True

    def write_held(self) -> None:
        held, self._held = self._held, []
        for write, args in held:
            try:
                write(*args)
            except Exception:
                log.exception("the flight recorder could not take an event that it had kept")

    def _note(self, kind: str, facts: dict, at: str = "") -> None:
        category = "runs"
        if kind in ("rule", "phone", "machine"):
            category = "security"
        elif kind not in RUN_KINDS and kind != "scorecard" and facts.get("run_id") is None:
            category = "admin"
        if not self._wanted(category):
            return
        # Hidden first, cut afterwards: half a secret would not be recognized any more.
        kind, title, status, detail = describe(kind, self.admin.redactor.value(facts))
        tokens_in, tokens_out, guessed = tokens_of(facts) if kind == "model_call" else (0, 0, False)
        if guessed:
            detail["tokens_estimated"] = True
        money = prices.cost(self.db, facts.get("provider_id"), str(facts.get("model") or ""), tokens_in, tokens_out) \
            if kind == "model_call" else None
        self._store(kind, category, str(facts.get("actor") or ""), title, status, detail, facts.get("run_id"), facts.get("program_id"),
                    _count(facts.get("ms")), tokens_in, tokens_out, money, at)

    def audited(self, actor: str, action: str, detail: Any, at: str = "") -> None:
        """``at``: when it happened. That can be minutes ago, when the database was being copied (audit.py)."""
        if action.startswith("tool."):
            return                              # the runtime notes these itself, with their result
        if self._hold(self.audited, actor, action, detail, at):
            return                              # there were too many for audit.py to keep
        category = "security" if action.startswith(SECURITY) else "admin"
        data = serialize.loads(detail, {}) if isinstance(detail, str) else detail
        data = data if isinstance(data, dict) else {"text": detail}
        if not self._wanted(category):
            return
        number = data.get("program_id")
        data = self.admin.redactor.value(data)
        self._store("change", category, actor, _line(action), "", {"action": action, **data}, None,
                    number if isinstance(number, int) and not isinstance(number, bool) else None, 0, 0, 0, None, at)

    def _wanted(self, category: str) -> bool:
        return bool((self.settings()["on"] or self.admin.syslog.wants(category)) and self.admin.may_write())

    def _store(self, kind: str, category: str, actor: str, title: str, status: str, detail: dict, run_id: Any, program_id: Any,
               ms: int, tokens_in: int, tokens_out: int, money: float | None, at: str = "") -> None:
        settings = self.settings()
        forward = self.admin.syslog.wants(category)
        text = clip(detail, DETAIL_CHARS)
        at = at or serialize.now_iso()
        event_id = None
        if settings["on"]:
            size = len(text.encode("utf-8", "replace")) + len(title) + ROW_COST
            event_id = self.db.x(
                "INSERT INTO admin_events(at, run_id, program_id, kind, category, actor, title, status, ms, tokens_in, tokens_out, cost, "
                "detail, size) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (at, run_id, program_id, kind, category, actor, title, status, ms, tokens_in, tokens_out, money, text, size))
            if self._totals is not None:
                self._totals = [self._totals[0] + 1, self._totals[1] + size]
            self._since_prune += 1
            if self._since_prune >= PRUNE_EVERY:
                self.prune()
            self._tell(run_id, program_id)
        if forward:
            row = self.db.one("SELECT slug FROM programs WHERE id=?", (program_id,)) if program_id else None
            self.admin.syslog.take({
                "id": event_id, "at": at, "run_id": run_id, "program_id": program_id, "kind": kind, "category": category, "actor": actor,
                "title": title, "status": status, "ms": ms, "tokens_in": tokens_in, "tokens_out": tokens_out, "cost": money,
                "detail": serialize.loads(text, {}), "program": row["slug"] if row else ""})

    def _tell(self, run_id: Any, program_id: Any) -> None:
        """Open pages read the run again, at most about once a second."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if run_id in self._told:
            return

        def publish() -> None:
            self._told.pop(run_id, None)
            self.ctx.events.publish("admin.recorder", {"run_id": run_id, "program_id": program_id})
        self._told[run_id] = time.monotonic()
        loop.call_later(0.8, publish)

    def prune(self) -> None:
        """Oldest first, in batches, until the age, the size and the number of events are within the limits."""
        self._since_prune = 0
        if not self.admin.may_write():
            return
        if self._totals is None:
            row = self.db.one("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS size FROM admin_events") or {}
            self._totals = [int(row.get("n") or 0), int(row.get("size") or 0)]
        settings = self.settings()
        before = (datetime.now(timezone.utc) - timedelta(days=settings["days"])).strftime("%Y-%m-%dT%H:%M:%S")
        for _ in range(50):
            if self._drop("SELECT id FROM admin_events WHERE at < ? ORDER BY at LIMIT ?", (before, PRUNE_BATCH)) < PRUNE_BATCH:
                break
        for _ in range(500):
            if self._totals[1] <= settings["max_mb"] * 1024 * 1024 and self._totals[0] <= MAX_ROWS:
                break
            if not self._drop("SELECT id FROM admin_events ORDER BY id LIMIT ?", (PRUNE_BATCH,)):
                break

    def _drop(self, which: str, params: tuple) -> int:
        """Delete these events, and take them off the totals. Counting all of them each time would hold everything up."""
        with self.db.tx():
            row = self.db.one("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS size FROM admin_events WHERE id IN (%s)" % which, params) or {}
            gone = self.db.x("DELETE FROM admin_events WHERE id IN (%s)" % which, params) if row.get("n") else 0
        if self._totals is not None:
            self._totals = [self._totals[0] - gone, self._totals[1] - int(row.get("size") or 0)]
        return gone

    # -- life ------------------------------------------------------------------------------------
    async def start(self) -> None:
        if self.admin.may_write():
            # Of programs that an older version of Cybertron has deleted, which did not know this table.
            for row in self.db.q("SELECT DISTINCT program_id AS id FROM admin_events WHERE program_id IS NOT NULL AND program_id NOT IN "
                                 "(SELECT id FROM programs)"):
                self.program_deleted(row["id"], "")
            # Runs that the last stop of the server cut off have no ending yet.
            for run in self.db.q(
                    "SELECT r.id, r.program_id, r.status FROM runs r WHERE r.status<>'running' AND r.id IN (SELECT run_id FROM admin_events "
                    "WHERE kind='run_started' ORDER BY id DESC LIMIT 500) AND NOT EXISTS (SELECT 1 FROM admin_events e WHERE e.run_id=r.id "
                    "AND e.kind='run_ended')"):
                self.note("run_ended", run_id=run["id"], program_id=run["program_id"], outcome=run["status"], error="", reason="")
            self.prune()
        self.admin.spawn(self._loop(), "recorder")

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(3600)
            with contextlib.suppress(Exception):
                self.prune()

    def program_deleted(self, program_id: int, slug: str) -> None:
        self.db.x("DELETE FROM admin_events WHERE program_id=? AND kind<>'change'", (program_id,))
        self.db.x("UPDATE admin_events SET program_id=NULL WHERE program_id=?", (program_id,))
        self._totals = None

    # -- reading ---------------------------------------------------------------------------------
    @staticmethod
    def event(row: dict) -> dict:
        return {key: row[key] for key in ("id", "at", "run_id", "program_id", "kind", "category", "actor", "title", "status", "ms",
                                          "tokens_in", "tokens_out", "cost")} | {"detail": serialize.loads(row["detail"], {})}

    def facts(self, run_id: int, limit: int = 2000) -> list[dict]:
        return [self.event(row) for row in self.db.q("SELECT * FROM admin_events WHERE run_id=? ORDER BY id LIMIT ?", (run_id, limit))]

    def run_cost(self, run_id: int) -> tuple[float, bool]:
        """Dollars so far, and whether there were calls whose price nobody knows."""
        row = self.db.one("SELECT COALESCE(SUM(cost), 0) AS cost, SUM(cost IS NULL AND status='ok') AS unknown FROM admin_events "
                          "WHERE run_id=? AND kind='model_call'", (run_id,)) or {}
        return float(row.get("cost") or 0), bool(row.get("unknown"))

    def _run(self, row: dict) -> dict:
        marks = ",".join("?" * len(PROBLEMS))
        sums = self.db.one(
            "SELECT COUNT(*) AS events, SUM(kind='model_call') AS calls, SUM(kind IN ('tool','file')) AS tools, SUM(kind='file') AS files, "
            "SUM(kind='approval' AND status='pending') AS approvals, COALESCE(SUM(tokens_in),0) AS tokens_in, "
            "COALESCE(SUM(tokens_out),0) AS tokens_out, COALESCE(SUM(cost),0) AS cost, SUM(kind='model_call' AND cost IS NULL AND status='ok') "
            "AS unknown, SUM(kind<>'run_ended' AND status IN (%s)) AS problems, SUM(kind='run_started') AS starts FROM admin_events "
            "WHERE run_id=?" % marks, (*PROBLEMS, row["id"])) or {}
        team = self.db.one("SELECT chain_id FROM team_runs WHERE run_id=? AND chain_id IS NOT NULL ORDER BY id DESC LIMIT 1", (row["id"],))
        return {
            "id": row["id"], "program_id": row["program_id"], "source": row["source"], "outcome": row["status"], "error": self.admin.redactor.text(
                row["error"] or ""), "started_at": row["started_at"], "ended_at": row["ended_at"], "chain_id": team["chain_id"] if team else None,
            **{key: int(sums.get(key) or 0) for key in ("events", "calls", "tools", "files", "approvals", "tokens_in", "tokens_out", "problems")},
            "cost": float(sums.get("cost") or 0), "cost_unknown": bool(sums.get("unknown")), "complete": bool(sums.get("starts"))}

    def runs(self, program_id: int | None, outcome: str, before: int | None, text: str, limit: int) -> list[dict]:
        where, params = ["EXISTS (SELECT 1 FROM admin_events e WHERE e.run_id=r.id)"], []
        if program_id is not None:
            where.append("r.program_id=?")
            params.append(program_id)
        if outcome == "problems":
            where.append("(r.status IN ('error','max_steps','interrupted') OR EXISTS (SELECT 1 FROM admin_events e WHERE e.run_id=r.id AND "
                         "e.status IN (%s)))" % ",".join("?" * len(PROBLEMS)))
            params += PROBLEMS
        elif outcome:
            where.append("r.status=?")
            params.append(outcome)
        if before is not None:
            where.append("r.id<?")
            params.append(before)
        if text:
            where.append("EXISTS (SELECT 1 FROM admin_events e WHERE e.run_id=r.id AND (instr(lower(e.title), ?) OR instr(lower(e.detail), ?)))")
            params += [text.lower()] * 2
        rows = self.db.q("SELECT r.* FROM runs r WHERE %s ORDER BY r.id DESC LIMIT ?" % " AND ".join(where), (*params, limit))
        return [self._run(row) for row in rows]

    def usage(self) -> dict:
        row = self.db.one("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS size, MIN(at) AS oldest FROM admin_events") or {}
        return {"events": row.get("n") or 0, "bytes": row.get("size") or 0, "oldest": row.get("oldest")}

    # -- routes ----------------------------------------------------------------------------------
    def routes(self, router: Any) -> None:
        base = "/api/admin/recorder"
        router.add_get(base + "/runs", self.get_runs)
        router.add_get(base + r"/runs/{id:\d+}", self.get_run)
        router.add_get(base + r"/chains/{id:\d+}", self.get_chain)
        router.add_get(base + "/changes", self.get_changes)
        router.add_get(base + "/settings", self.get_settings)
        router.add_put(base + "/settings", self._put_settings)
        router.add_get(base + "/prices", self.get_prices)
        router.add_put(base + "/prices", self._put_prices)
        router.add_post(base + "/clear", self._clear)

    async def get_runs(self, request: Any) -> Any:
        limit = query_int(request, "limit", 50, 1, 200)
        rows = self.runs(query_int(request, "program", None, 1, 2**62), query_text(request, "outcome", 20),
                         query_int(request, "before", None, 1, 2**62), query_text(request, "text", 100), limit + 1)
        return json_response({"runs": rows[:limit], "more": len(rows) > limit, "on": self.settings()["on"]})

    async def get_run(self, request: Any) -> Any:
        run_id = path_int(request, "id")
        row = self.db.one("SELECT * FROM runs WHERE id=?", (run_id,))
        after = query_int(request, "after", 0, 0, 2**62)
        rows = self.db.q("SELECT * FROM admin_events WHERE run_id=? AND id>? ORDER BY id LIMIT ?", (run_id, after, PAGE_EVENTS + 1))
        if row is None or (not rows and not after):
            raise ApiError(404, "Nothing was recorded for this run, or it is no longer kept.")
        return json_response({"run": self._run(row), "events": [self.event(r) for r in rows[:PAGE_EVENTS]], "more": len(rows) > PAGE_EVENTS})

    async def get_chain(self, request: Any) -> Any:
        """The runs of several programs that one request between programs has caused, as one timeline."""
        chain = path_int(request, "id")
        runs = self.db.q("SELECT r.* FROM runs r WHERE r.id IN (SELECT run_id FROM team_runs WHERE chain_id=?) ORDER BY r.id LIMIT 100", (chain,))
        rows = self.db.q("SELECT * FROM admin_events WHERE run_id IN (SELECT id FROM runs WHERE id IN (SELECT run_id FROM team_runs WHERE "
                         "chain_id=?) ORDER BY id LIMIT 100) ORDER BY id LIMIT ?", (chain, CHAIN_EVENTS + 1))
        if not rows:
            raise ApiError(404, "Nothing was recorded for these messages, or it is no longer kept.")
        return json_response({"runs": [self._run(r) for r in runs], "events": [self.event(r) for r in rows[:CHAIN_EVENTS]],
                              "more": len(rows) > CHAIN_EVENTS})

    async def get_changes(self, request: Any) -> Any:
        """Changes of settings and everything else that does not belong to a run."""
        before = query_int(request, "before", 2**62, 1, 2**62)
        rows = self.db.q("SELECT * FROM admin_events WHERE run_id IS NULL AND id<? ORDER BY id DESC LIMIT 101", (before,))
        return json_response({"events": [self.event(r) for r in rows[:100]], "more": len(rows) > 100})

    async def get_settings(self, request: Any) -> Any:
        return json_response({"settings": self.settings(), "limits": LIMITS, "usage": self.usage()})

    async def _put_settings(self, request: Any) -> Any:
        body = await read_json(request)
        old = self.settings()
        new = {"on": as_bool(body, "on", old["on"]), **{key: as_int(body, key, old[key], *LIMITS[key]) for key in LIMITS}}
        if not new["on"]:
            self.admin.log("user", "recorder.settings", new)        # the last thing it records
        self.db.set_setting("admin_recorder", json.dumps(new))
        self._settings = None
        if new["on"]:
            self.admin.log("user", "recorder.settings", new)
        self.prune()
        return await self.get_settings(request)

    def _models(self) -> list[dict]:
        names = {row["id"]: row["name"] for row in self.db.q("SELECT id, name FROM providers")}
        found: dict[str, dict] = {}

        def add(provider_id: Any, model: Any) -> None:
            if provider_id in names and model:
                key = prices.key_of(provider_id, str(model))
                found.setdefault(key, {"provider_id": provider_id, "provider": names[provider_id], "model": str(model)})
        default = self.db.one("SELECT id FROM providers ORDER BY is_default DESC, id LIMIT 1") or {}
        for row in self.db.q("SELECT id, model FROM providers ORDER BY id"):
            add(row["id"], row["model"])
        for row in self.db.q("SELECT DISTINCT provider_id, model FROM programs WHERE model IS NOT NULL AND model<>''"):
            add(row["provider_id"] or default.get("id"), row["model"])
        for key in prices.read(self.db):
            number, _, model = key.partition(":")
            add(int(number) if number.isdigit() else None, model)
        return list(found.values())

    async def get_prices(self, request: Any) -> Any:
        known = prices.read(self.db)
        return json_response({"prices": [{**m, "price": known.get(prices.key_of(m["provider_id"], m["model"]))} for m in self._models()]})

    async def _put_prices(self, request: Any) -> Any:
        body = await read_json(request)
        entries = body.get("prices")
        if not isinstance(entries, list) or len(entries) > prices.MAX_PRICES:
            raise ApiError(400, "prices must be a list with at most %d entries" % prices.MAX_PRICES)
        out = {}
        for entry in entries:
            entry = entry if isinstance(entry, dict) else {}
            model, number, price = entry.get("model"), entry.get("provider_id"), entry.get("price")
            if not isinstance(model, str) or not model.strip() or len(model) > 200 or not isinstance(number, int) or isinstance(number, bool):
                raise ApiError(400, "Each price needs a provider and a model.")
            if price is None:
                continue
            if not prices._valid(price):
                raise ApiError(400, "A price must be a number from 0 to %d dollars per million tokens." % prices.MAX_PRICE)
            out[prices.key_of(number, model.strip())] = price
        prices.write(self.db, out)
        self.admin.log("user", "recorder.prices", {"models": len(out)})
        return await self.get_prices(request)

    async def _clear(self, request: Any) -> Any:
        get_ctx(request)
        await read_json(request, allow_empty=True)
        gone = self.db.x("DELETE FROM admin_events")
        self._totals = None
        self.admin.log("user", "recorder.cleared", {"events": gone})
        self.ctx.events.publish("admin.recorder", {"run_id": None, "program_id": None})
        return json_response({"ok": True, "removed": gone})
