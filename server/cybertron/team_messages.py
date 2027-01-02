"""Messages between programs (SPEC Deviations "Program teams"): storing, delivering, limits, stopping.

How it works, in short:

* A program sends with a tool and never waits. ``pump`` decides what is delivered next and starts a *wake
  run* of the receiving program for it. Everything a request sets off belongs to one *chain*.
* Another program's text only reaches a model as the result of ``team_inbox`` (team_tools.py). What a run
  has opened is in ``team_opened``, and whose text a program has ever read in ``team_exposure``. What a run
  may do follows from these two and from ``team_runs``, never from the transcript.
* The policy is asked when a message is sent, when a run starts for it, and when it is opened.
* ``settle`` makes sure that every request ends and that whoever asked hears of it. It runs at the end of
  every ``change``, inside the same transaction.
* A task is a message like a question, but its wake run has all the tools of the receiving program. A program
  that oversees others can put an item on the user's list (``team_escalations``). The user's answer starts a
  wake run in the same chain, which is queued like a notice and never through ``Runtime.submit``.

All of it is synchronous except the look at the VM before a delivery, so that nothing can happen between
a check and what depends on it. Nothing here ever reads a meaning from a text.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Iterator

from . import serialize, team_tools, teams
from . import team_policy as policy
from .api_util import ApiError, maintenance
from .team_policy import NOTE, OUTCOME, QUESTION, REPLY, REQUESTS, TASK, Org, Policy
from .team_tools import FULL, READ, TeamError

log = logging.getLogger("cybertron.team_messages")

NOT_IN_ORDER = "Messages between programs do not work at the moment. The user has been told."
WAKE, OWN = "wake", "own"
OPEN, DONE, CLOSED = "open", "done", "closed"           # of a chain
WAITING, OPENED = "waiting", "opened"                   # of a message; everything else is final
TICK_SECONDS = 30.0
REFUSAL_SECONDS = 600.0                                 # one audit entry per pair and reason in this time
MAX_ATTEMPTS = 2                # wake runs that ended without opening a message, or in an error with it open
KEEP_MESSAGES = 10_000
KEEP_BYTES = 64 * 1024 * 1024
KEEP_ESCALATIONS = 1000         # items on the user's list that have ended
MIN_CALLS = 5                   # a wake run may always call its model this often
LAST_CALLS = 2                  # ... and the last of them are kept for the reply
KEY_COUNTER = "team_counter"
GRID_LIMITS = ("runs_per_hour", "runs_per_day", "model_calls_per_day")

_REQ = "('question','task')"
_LIVE = "('open','answered')"   # an item on the user's list that waits for the user, or whose answer waits for the program
_LIGHT = ("id, chain_id, hop, level, reply_level, kind, from_id, from_slug, from_name, to_id, to_slug, to_name, reply_to, via, "
          "state, quiet, attempts, failures, sent_no, opened_no, created_at, opened_at")


class _Undo(Exception):
    """Leaves a change so that nothing of it is saved."""


@dataclass
class TeamRun:
    """A run of a program, as far as messages are concerned. ``id`` is the row in ``team_runs``: a wake
    run has one from the start, an own run gets one when it first opens or sends something."""

    program_id: int
    kind: str
    started_by: str                     # user | routine | message | outcome | answer
    run_id: int | None = None
    id: int | None = None
    reminded: bool = False              # has it been told that it owes an answer?
    last_calls: bool = False            # ... and that only the reply is left?
    worked: float = 0.0                 # seconds it has worked, as ``tick`` sees it
    timed_out: bool = False             # was it stopped because of that?
    waited: float = 0.0                 # seconds it has waited for the user


class _After:
    """What has to happen once a change is saved: nobody may hear of something that is then undone."""

    def __init__(self) -> None:
        self.messages: dict[int, None] = {}
        self.chains: dict[int, None] = {}
        self.escalations: dict[int, None] = {}
        self.programs: dict[int, None] = {}
        self.audit: list[tuple[str, str, dict]] = []
        self.stop: dict[int, str] = {}                  # team_runs.id -> why
        self.ending: set[int] = set()                   # team_runs.id: whoever makes this change stops it himself
        self.notices: list[tuple[int, str]] = []
        self.poke = False


def _ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class TeamMessages:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self._after: _After | None = None
        self._refused: dict[tuple, list] = {}           # (sender, receiver, reason, origin) -> [since, how often]
        # Programs whose desktop the user is stopping. True: the STOP that is part of it is still to come.
        self._desktop_off: dict[int, bool] = {}
        self._ticked = time.monotonic()
        self._leaving: set[int] = set()                 # being deleted right now
        self.in_order = True            # False: ``prepare`` has failed, and nothing is sent, opened or delivered
        self._kill_owed = False         # ... nor has closing everything for the kill switch worked
        self._ready = False
        self._again = False
        self._pumping: asyncio.Task | None = None
        self._ticker: asyncio.Task | None = None

    @property
    def db(self):
        return self.ctx.db

    # =============================================================================================
    # one change at a time
    # =============================================================================================
    @contextlib.contextmanager
    def change(self) -> Iterator[_After]:
        """A transaction that ends with ``settle``. A change inside another one joins it. Events, audit
        entries and stops follow once it is saved, and do not happen at all when it is undone."""
        if self._after is not None:
            yield self._after
            return
        after = self._after = _After()
        try:
            with self.db.tx():
                yield after
                self.settle(after)
        finally:
            self._after = None
        self._carry_out(after)

    @contextlib.contextmanager
    def _change_of(self, run: TeamRun) -> Iterator[_After]:
        """A change that this run makes. When it is undone, so is the row that it gave the run: SQLite gives
        that number to the next row, which can be the run of another program."""
        known = run.id
        try:
            with self.change() as after:
                yield after
        except BaseException:
            run.id = known
            raise

    def _carry_out(self, after: _After) -> None:
        """The change is saved, so none of this may fail for whoever has made it, and a fault in one step must
        not keep the others from happening: least of all a stop."""
        for actor, action, detail in after.audit:
            self._step(self.ctx.audit.log, actor, action, detail)
        self._step(self._tell_pages, after)
        for run_id, why in after.stop.items():
            self._step(self._stop_run, run_id, why, after.ending)
        for program_id, text in after.notices:
            self._step(self.ctx.runtime.add_notice, program_id, text)
        for program_id in after.programs:
            self._step(self.ctx.programs.publish, program_id)
        if after.messages or after.chains or after.programs or after.escalations:
            teams.refresh(self.ctx)
        if after.poke or after.messages:
            self.poke()

    @staticmethod
    def _step(what: Any, *args: Any) -> None:
        try:
            what(*args)
        except Exception:
            log.exception("team messages: a change is saved, but something that follows from it failed")

    def _stop_run(self, team_run: int, why: str, ending: set[int]) -> None:
        runtime = self.ctx.runtime
        row = self.db.one("SELECT program_id FROM team_runs WHERE id=? AND outcome IS NULL", (team_run,))
        if row is not None and row["program_id"] is not None and team_run not in ending and not runtime.kill:
            runtime.stop_team_run(row["program_id"], team_run, why)         # (the kill switch stops everything itself)

    def _tell_pages(self, after: _After) -> None:
        if after.messages:
            marks = ",".join("?" * len(after.messages))
            for row in self.db.q(f"SELECT id, chain_id, from_id, to_id, kind, state FROM team_messages WHERE id IN ({marks}) "
                                 "ORDER BY id", list(after.messages)):
                self.ctx.events.publish("team.message", row)
        for chain_id in after.chains:
            row = self.db.one("SELECT id, state FROM team_chains WHERE id=?", (chain_id,))
            if row is not None:
                self.ctx.events.publish("team.chain", row)

    def _next_no(self) -> int:
        """The next place in the one order of everything that is sent and opened. Not the clock: that can
        be set back."""
        self.db.x("INSERT INTO settings(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1",
                  (KEY_COUNTER,))
        return int(self.db.get_setting(KEY_COUNTER) or 1)

    # -- settle -----------------------------------------------------------------------------------
    def settle(self, after: _After) -> None:
        """Apply the rules by which everything ends, until nothing changes any more."""
        limits = teams.limits(self.db)
        for _ in range(1000):
            if not self._settle_once(after, limits):
                break
        else:
            log.error("the messages do not come to rest")
        # A wake run whose chain is closed has nothing left to do. One that the user has joined has, unless it was
        # the user who stopped the chain.
        for row in self.db.q("SELECT r.id FROM team_runs r JOIN team_chains c ON c.id=r.chain_id WHERE r.outcome IS NULL "
                             "AND r.kind='wake' AND c.state='closed' AND (r.user_wrote=0 OR c.reason IN ('user','kill'))"):
            after.stop.setdefault(row["id"], "chain")

    def _settle_once(self, after: _After, limits: dict[str, int]) -> bool:
        db, changed = self.db, False
        # Nothing waits in a closed chain. An older version closes one by deleting whoever started it.
        for row in db.q(f"SELECT m.id, m.kind, c.reason FROM team_messages m JOIN team_chains c ON c.id=m.chain_id AND c.state='closed' "
                        f"WHERE m.state='waiting' OR (m.state='opened' AND m.kind IN {_REQ})"):
            changed |= self._end(after, row["id"], "stopped" if row["kind"] in REQUESTS else "blocked", row["reason"], quiet=True)
        # Nor does an item on the user's list. A version that knows no such items marks their chain as done, and
        # cannot say whether the kill switch was used meanwhile: then the item closes too.
        for row in db.q("SELECT e.*, c.reason AS why, c.program_id AS starter FROM team_escalations e LEFT JOIN team_chains c "
                        f"ON c.id=e.chain_id WHERE e.state IN {_LIVE} AND (c.id IS NULL OR c.state != 'open')"):
            changed |= self._close_escalation(after, row, self._with_its_chain(row, row["why"], row["starter"]))
        # Time. A request that was opened once keeps the later limit, also if it has to wait again.
        finish = _ago(limits["finish_days"] * 86400)
        for row in db.q(f"SELECT {_LIGHT} FROM team_messages WHERE state IN ('waiting','opened') AND ("
                        f"(kind IN {_REQ} AND opened_at IS NULL AND created_at < ?) OR (kind IN {_REQ} AND opened_at < ?) "
                        f"OR (kind NOT IN {_REQ} AND state='waiting' AND created_at < ?))",
                        (_ago(limits["open_hours"] * 3600), finish, finish)):
            if self._end(after, row["id"], "expired"):
                changed = True
                # The items that were written for it close too, answered or not: an answer that is given or delivered
                # later would start a run for a request that has ended. The program is not told: it has nothing left
                # to do for them.
                for item in self._items_for(row) if row["kind"] in REQUESTS else ():
                    self._close_escalation(after, item, "request")
        # After the requests: an item that goes with its request starts no run that says it was not answered in time.
        for row in db.q("SELECT * FROM team_escalations WHERE state='open' AND created_at < ?", (finish,)):
            changed |= self._close_escalation(after, row, "expired", tell=True)
        # Whoever asked hears that a request ended without a reply he can read.
        for row in db.q(f"SELECT m.* FROM team_messages m JOIN team_chains c ON c.id=m.chain_id AND c.state='open' "
                        f"WHERE m.kind IN {_REQ} AND m.state NOT IN ('waiting','opened') AND m.quiet=0 AND m.from_id IS NOT NULL "
                        "AND NOT EXISTS (SELECT 1 FROM team_messages r WHERE r.reply_to=m.id AND (r.kind='outcome' OR r.state NOT IN ('blocked','expired'))) "
                        "ORDER BY m.id"):
            after.messages[db.x(
                "INSERT INTO team_messages(chain_id, hop, level, kind, to_id, to_slug, to_name, to_model, reply_to, subject, body, via, "
                "state, sent_no, created_at) VALUES(?,?,?,'outcome',?,?,?,?,?,'','','[]','waiting',?,?)",
                (row["chain_id"], row["hop"], row["reply_level"], row["from_id"], row["from_slug"], row["from_name"], row["from_model"],
                 row["id"], self._next_no(), serialize.now_iso()))] = None
            if row["state"] == "expired":
                # It expired because nobody has released the messages since the restart: then this waits too.
                db.x("UPDATE team_programs SET hold='restart' WHERE program_id=? AND hold IS NULL AND EXISTS "
                     "(SELECT 1 FROM team_programs t WHERE t.program_id=? AND t.hold='restart')", (row["from_id"], row["to_id"]))
            changed = True
        # A request nobody works on any more, and which does not wait for something passed on.
        for row in db.q(f"SELECT id, chain_id, to_id, opened_no FROM team_messages WHERE state='opened' AND kind IN {_REQ}"):
            if not self._worked_on(row) and not self._passed_on(row):
                changed |= self._end(after, row["id"], "unanswered")
        if changed:
            return True                     # first whatever follows from that: an outcome belongs to an open chain
        for row in db.q(
                f"SELECT id FROM team_chains c WHERE state='open' AND NOT EXISTS (SELECT 1 FROM team_messages m WHERE m.chain_id=c.id AND ("
                f"(m.kind IN {_REQ} AND m.state IN ('waiting','opened')) OR (m.kind IN ('reply','outcome') AND m.state='waiting'))) "
                f"AND NOT EXISTS (SELECT 1 FROM team_escalations e WHERE e.chain_id=c.id AND e.state IN {_LIVE}) "
                "AND NOT EXISTS (SELECT 1 FROM team_runs r WHERE r.chain_id=c.id AND r.outcome IS NULL)"):
            db.x("UPDATE team_chains SET state='done' WHERE id=?", (row["id"],))
            after.chains[row["id"]] = None
            changed = True
        return changed

    def _worked_on(self, request: dict) -> bool:
        """Is there a run that can still answer it? Any run of its receiver that has opened it, and every
        wake run of its receiver in the same chain."""
        return self.db.one(
            "SELECT 1 AS n FROM team_runs r WHERE r.program_id=? AND r.outcome IS NULL AND ((r.kind='wake' AND r.chain_id=?) "
            "OR EXISTS (SELECT 1 FROM team_opened o WHERE o.team_run_id=r.id AND o.message_id=?)) LIMIT 1",
            (request["to_id"], request["chain_id"], request["id"])) is not None

    def _passed_on(self, request: dict) -> bool:
        """Does its receiver wait for something that it sent in this chain after it opened the request: another
        request, or an item on the user's list? "After" matters: two programs that ask each other must not
        keep each other waiting for ever."""
        params = (request["chain_id"], request["to_id"], request["opened_no"] or 0)
        return self.db.one(
            f"SELECT 1 AS n FROM team_messages m WHERE m.chain_id=? AND m.from_id=? AND m.kind IN {_REQ} AND m.sent_no > ? AND ("
            "m.state IN ('waiting','opened') OR EXISTS (SELECT 1 FROM team_messages r WHERE r.reply_to=m.id AND r.state='waiting')) LIMIT 1",
            params) is not None or self.db.one(
            f"SELECT 1 AS n FROM team_escalations e WHERE e.chain_id=? AND e.program_id=? AND e.sent_no > ? AND (e.state IN {_LIVE} "
            "OR EXISTS (SELECT 1 FROM team_messages o WHERE o.id=e.told_by AND o.state='waiting')) LIMIT 1", params) is not None

    def _end(self, after: _After, message_id: int, state: str, reason: str | None = None, quiet: bool = False) -> bool:
        """Give a message its final state. ``quiet``: whoever asked is not told."""
        if not self.db.x("UPDATE team_messages SET state=?, reason=COALESCE(?, reason), ended_at=?, quiet=MAX(quiet, ?) WHERE id=? "
                         f"AND (state='waiting' OR (state='opened' AND kind IN {_REQ}))",
                         (state, reason, serialize.now_iso(), int(quiet), message_id)):
            return False
        after.messages[message_id] = None
        return True

    def _close_chain(self, after: _After, chain_id: int, reason: str) -> None:
        """Everything that waits in it ends; its wake runs are stopped (``settle``)."""
        if not self.db.x("UPDATE team_chains SET state='closed', reason=? WHERE id=? AND state!='closed'", (reason, chain_id)):
            return
        after.chains[chain_id] = None
        for row in self.db.q("SELECT id, kind FROM team_messages WHERE chain_id=? AND state IN ('waiting','opened')", (chain_id,)):
            self._end(after, row["id"], "stopped" if row["kind"] in REQUESTS else "blocked", reason, quiet=True)
        starter = (self.db.one("SELECT program_id FROM team_chains WHERE id=?", (chain_id,)) or {}).get("program_id")
        for row in self.db.q(f"SELECT * FROM team_escalations WHERE chain_id=? AND state IN {_LIVE}", (chain_id,)):
            self._close_escalation(after, row, self._with_its_chain(row, reason, starter))

    @staticmethod
    def _with_its_chain(item: dict, reason: str | None, starter: int | None) -> str:
        """Why an item closes with its chain. What the user did to the chain holds for every item in it. What
        happened to the program that started the chain (a stop, a reset, its deletion) did not happen to
        another program that has an item there: its item only says that the messages were stopped."""
        return reason if reason in ("user", "kill") or (reason and item["program_id"] == starter) else "chain"

    def _take_out(self, after: _After, program_id: int, chain_id: int, reason: str) -> None:
        """The program no longer takes part in the chain: what it worked on ends, and what it passed on."""
        db = self.db
        chain = db.one("SELECT program_id, state FROM team_chains WHERE id=?", (chain_id,))
        if chain is None or chain["state"] != OPEN:
            return
        if chain["program_id"] == program_id:
            self._close_chain(after, chain_id, reason)          # nobody is left to use the results
            return
        # What it has put on the user's list there, also what is answered: an answer it has not got yet would be
        # a "yes" to something it is no longer working on. Before anything else, so that they close for what
        # happened to this program, and not for what that sets off further down and round to it again.
        for row in db.q(f"SELECT * FROM team_escalations WHERE chain_id=? AND program_id=? AND state IN {_LIVE}", (chain_id, program_id)):
            self._close_escalation(after, row, reason)
        # Then what it has passed on, all the way down: whoever is called off there is not told that something
        # he asked for on the way has ended, too.
        for row in db.q(f"SELECT {_LIGHT} FROM team_messages WHERE chain_id=? AND from_id=? AND kind IN {_REQ} "
                        "AND state IN ('waiting','opened') ORDER BY id", (chain_id, program_id)):
            self._cancel(after, row, reason)
        # It has opened these, perhaps in a run that was interrupted: half done. What it has not seen waits.
        for row in db.q(f"SELECT id FROM team_messages WHERE chain_id=? AND to_id=? AND kind IN {_REQ} AND state IN ('waiting','opened') "
                        "AND opened_at IS NOT NULL", (chain_id, program_id)):
            self._end(after, row["id"], "stopped", reason)
        for row in db.q("SELECT id, reply_to FROM team_messages WHERE chain_id=? AND to_id=? AND kind IN ('reply','outcome') "
                        "AND state='waiting'", (chain_id, program_id)):
            db.x("UPDATE team_messages SET quiet=1 WHERE id=?", (row["reply_to"],))     # its work here has ended
            self._end(after, row["id"], "blocked", reason)

    def _sent_for(self, request: dict) -> tuple:
        """What counts as passed on for a request that has just ended, as the parameters (chain, receiver, after this
        number, before this number, both levels?, level) of the queries that look for it: what its receiver sent, or
        put on the user's list, since it opened it

        - in a run at the level of this request: a run for a question works on no task, and a run for a task on no
          question. So a task that its sender gave meanwhile is not taken for one that was passed on for a question,
          and the cascade does not come round and end what nobody called off;
        - and before it opened another request of that level which it still has open: what it sent after that may be
          for the other one. (All of it, if there is none. Nothing, if it had one of those open before this one.)
          Two tasks that are called off one after the other leave nothing behind that way, whichever goes first.

        A task takes with it what was sent at the lower level, too, unless its receiver has a question open that this
        can be for: otherwise an item or a request for a question that is answered already would stay, and with it the
        work it leads to. Never the other way round: what a run with all tools sent does not go with a question."""
        db, receiver, chain_id, full = self.db, request["to_id"], request["chain_id"], int(request["level"] == FULL)
        other = db.one(f"SELECT MIN(COALESCE(opened_no, 0)) AS n FROM team_messages WHERE chain_id=? AND to_id=? AND kind IN {_REQ} "
                       "AND state IN ('waiting','opened') AND opened_at IS NOT NULL AND (COALESCE(level, '')='full')=?",
                       (chain_id, receiver, full))["n"]
        both = int(bool(full) and db.one(
            f"SELECT 1 AS n FROM team_messages WHERE chain_id=? AND to_id=? AND kind IN {_REQ} AND state IN ('waiting','opened') "
            "AND opened_at IS NOT NULL AND COALESCE(level, '') != 'full' LIMIT 1", (chain_id, receiver)) is None)
        return chain_id, receiver, request["opened_no"], other if other is not None else 2 ** 62, both, full

    def _items_for(self, request: dict) -> list[dict]:
        """The items that the receiver of a request which has just ended has put on the user's list for it."""
        if request["opened_no"] is None or request["to_id"] is None:
            return []
        return self.db.q("SELECT * FROM team_escalations WHERE chain_id=? AND program_id=? AND sent_no > ? AND sent_no < ? "
                         "AND (? OR (COALESCE(level, '')='full')=?) ORDER BY id", self._sent_for(request))

    def _cancel(self, after: _After, request: dict, reason: str, quiet: bool = True) -> None:
        """Nobody has a use for the answer: it ends, and so does what its receiver passed on for it. ``quiet``: its
        sender is not told, because it was the sender who called it off. What was passed on always ends quietly."""
        db, receiver, chain_id = self.db, request["to_id"], request["chain_id"]
        # Asked before anything ends: while it is open and waits for nothing that was passed on, every wake run of
        # its level counts as working on it (``_worked_on``), also one that never opened it.
        lone = request["state"] == "opened" and not self._passed_on(request)
        if not self._end(after, request["id"], "cancelled", reason, quiet=quiet) or receiver is None:
            return
        full, since = request["level"] == FULL, self._sent_for(request)
        items = self._items_for(request)                # before the cascade, which can end what the rule looks at
        about = {request["id"]}                         # ... and every answer to what it passed on
        if request["opened_no"] is not None:
            about |= {row["id"] for row in db.q(
                "SELECT r.id FROM team_messages r JOIN team_messages m ON m.id=r.reply_to WHERE r.chain_id=? AND r.to_id=? "
                "AND m.sent_no > ? AND m.sent_no < ? AND (? OR (COALESCE(m.reply_level, '')='full')=?)", since)}
            for row in db.q(f"SELECT {_LIGHT} FROM team_messages WHERE chain_id=? AND from_id=? AND kind IN {_REQ} AND sent_no > ? "
                            "AND sent_no < ? AND (? OR (COALESCE(reply_level, '')='full')=?) AND state IN ('waiting','opened') "
                            "ORDER BY id", since):
                self._cancel(after, row, reason)
            for row in db.q("SELECT r.id, r.reply_to FROM team_messages r JOIN team_messages m ON m.id=r.reply_to WHERE r.chain_id=? "
                            "AND r.to_id=? AND r.state='waiting' AND m.sent_no > ? AND m.sent_no < ? "
                            "AND (? OR (COALESCE(m.reply_level, '')='full')=?)", since):
                db.x("UPDATE team_messages SET quiet=1 WHERE id=?", (row["reply_to"],))
                self._end(after, row["id"], "blocked", reason)
            # ... and what it has put on the user's list since, with the word that such an item was closed. For the
            # item it is always the task that was called off: a reset or a delete happened to the program that gave
            # the task, not to the one that wrote the item.
            for row in items:
                self._close_escalation(after, row, "sender")
                if row["told_by"] is not None:
                    self._end(after, row["told_by"], "blocked", reason)
                    about.add(row["told_by"])                   # also one it has read: that was about this task, too
        # A run that works on this and on nothing else stops. Not one the user has written in, and the user's
        # answer to an item is that: the run that brings it is never called off by a program, whatever it has
        # opened. (Before it has taken the answer, it ends with its item, above.) Nor one that another request
        # needs: every wake run counts as working on what its program has open in the chain (``_worked_on``), so
        # while one of those at the level of the run waits for nothing that was passed on, the run goes on. The
        # same holds for this request (``lone``): a run that went on for it stops with it, opened or not.
        needed = {m["level"] == FULL for m in db.q(
            f"SELECT id, chain_id, to_id, opened_no, level FROM team_messages WHERE chain_id=? AND to_id=? AND kind IN {_REQ} "
            "AND state='opened'", (chain_id, receiver)) if not self._passed_on(m)}
        for run in db.q("SELECT id, named, level FROM team_runs WHERE program_id=? AND chain_id=? AND kind='wake' AND outcome IS NULL "
                        "AND user_wrote=0 AND COALESCE(started_by, '') != 'answer'", (receiver, chain_id)):
            ids = {i for i in serialize.loads(run["named"], []) if isinstance(i, int)}
            ids |= {r["message_id"] for r in db.q("SELECT message_id FROM team_opened WHERE team_run_id=?", (run["id"],))}
            on_it = bool(ids & about) or (lone and (run["level"] == FULL) == full)
            if on_it and not any(self._is_work(i) for i in ids - about) and (run["level"] == FULL) not in needed:
                after.stop.setdefault(run["id"], "cancelled")

    def _is_work(self, message_id: int) -> bool:
        """Could a run that was started for this message, or has opened it, still be busy with it? An answer
        has no end of its own: nobody knows when its reader is done with it."""
        return self.db.one("SELECT 1 AS n FROM team_messages WHERE id=? AND (state='waiting' "
                           "OR (state='opened' AND kind != 'note'))", (message_id,)) is not None

    def recheck(self, rules: Policy) -> dict:
        """The rules have changed, as part of the change that is open now. What they no longer allow ends at
        once; what only waits for the user goes on waiting. A request ends as if it had been called off: the run
        that works on it stops, its items close, and what was passed on for it ends, too (``_cancel``). Only its
        sender is told, who did not do it. Returns everything that ended, without any text."""
        out: dict[str, list[dict]] = {"ending": [], "blocked": []}
        if rules.org.problems:
            return out
        with self.change() as after:
            rows = self.db.q(f"SELECT {_LIGHT} FROM team_messages WHERE kind != 'outcome' AND (state='waiting' "
                             f"OR (state='opened' AND kind IN {_REQ})) ORDER BY id")
            for row in rows:
                # What was opened has been read already. Only its two ends still count.
                via = self._via(row) if row["state"] == WAITING else ()
                if not self._decide(rules, row, via, preview=True).lasting:
                    continue
                if row["kind"] in REQUESTS:
                    self._cancel(after, row, "policy", quiet=False)
                else:
                    self._end(after, row["id"], "blocked", "policy")
            for row in rows:                            # also what ended because of another one
                if self.db.one("SELECT state FROM team_messages WHERE id=?", (row["id"],))["state"] not in (WAITING, OPENED):
                    out["ending" if row["kind"] in REQUESTS else "blocked"].append({
                        "id": row["id"], "chain_id": row["chain_id"], "kind": row["kind"], "from_name": row["from_name"], "to_name": row["to_name"]})
            after.poke = True
        return out

    @staticmethod
    def _via(row: dict) -> list[int]:
        """Whose text it may carry. 0, which is nobody's id, when that cannot be read: text of nobody knows
        whom is not passed on."""
        via = serialize.loads(row["via"], None)
        return list(via) if isinstance(via, list) and all(type(p) is int for p in via) else [0]

    def _decide(self, rules: Policy, row: dict, via: Iterable[int], preview: bool = False) -> policy.Decision:
        """The policy about a message that is stored already."""
        request = None
        if row["kind"] == REPLY:
            asked = self.db.one("SELECT kind FROM team_messages WHERE id=?", (row["reply_to"],))
            request = asked["kind"] if asked else None
        return rules.decide(row["from_id"], row["to_id"], row["kind"], via, request=request, preview=preview)

    # =============================================================================================
    # what a run may do
    # =============================================================================================
    def begin(self, program_id: int, source: str, team_run: int | None) -> TeamRun | None:
        """A run is about to start. None for a wake run without a row, or one that was called off: it must
        not run."""
        if team_run is None:
            return TeamRun(program_id, OWN, "user" if source == "user" else "routine")
        row = self.db.one("SELECT r.* FROM team_runs r JOIN team_chains c ON c.id=r.chain_id AND c.state='open' "
                          "WHERE r.id=? AND r.program_id=? AND r.kind='wake' AND r.outcome IS NULL", (team_run, program_id))
        if row is not None and row["started_by"] == "answer" and self._answer_of(row, "answered") is None:
            return None                                 # the item was closed while its answer waited in the queue
        return TeamRun(program_id, WAKE, row["started_by"], id=team_run) if row is not None else None

    def started(self, run: TeamRun, run_id: int) -> None:
        run.run_id = run_id
        if run.id is not None:
            self.db.x("UPDATE team_runs SET run_id=?, started_at=? WHERE id=?", (run_id, serialize.now_iso(), run.id))

    def dropped(self, program_id: int, team_run: int) -> None:
        """The notice of a wake run was taken out of the queue again. What it was for goes on waiting."""
        with self.change():
            self.db.x("UPDATE team_runs SET outcome='cancelled', ended_at=? WHERE id=? AND program_id=? AND outcome IS NULL",
                      (serialize.now_iso(), team_run, program_id))

    def level(self, team_run: int | None) -> str:
        """Always from the table: the lower level for anything that is not clearly the higher one."""
        row = self.db.one("SELECT level FROM team_runs WHERE id=?", (team_run,)) if team_run is not None else None
        return FULL if row is not None and row["level"] == FULL else READ

    def read_only(self, run: TeamRun | None) -> bool:
        """May this run only look things up?"""
        return run is not None and run.kind == WAKE and self.level(run.id) != FULL

    def protected(self, run: TeamRun | None) -> bool:
        """Has this run read another program's text, or was it started to?"""
        return run is not None and (run.kind == WAKE or (run.id is not None and self.db.one(
            "SELECT 1 AS n FROM team_opened WHERE team_run_id=? LIMIT 1", (run.id,)) is not None))

    def _own_run(self, run: TeamRun) -> dict:
        """The row of this run; an own run gets it now."""
        if run.id is None:
            name = (self.db.one("SELECT name FROM programs WHERE id=?", (run.program_id,)) or {}).get("name")
            now = serialize.now_iso()
            run.id = self.db.x(
                "INSERT INTO team_runs(run_id, kind, started_by, program_id, program_name, level, hop, named, created_at, started_at) "
                "VALUES(?,?,?,?,?,?,0,'[]',?,?)", (run.run_id, OWN, run.started_by, run.program_id, name, FULL, now, now))
        row = self.db.one("SELECT * FROM team_runs WHERE id=? AND outcome IS NULL", (run.id,))
        if row is None or row["program_id"] != run.program_id:
            raise TeamError("This run has ended for messages.", "no_run")
        return row

    def origin(self, run: TeamRun | None, tool: str = "") -> dict | None:
        """Whose messages are behind what this run does, for approvals and questions. None only in a run of
        the program's own that has read none."""
        if not self.protected(run):
            return None
        ids = {r["message_id"] for r in self.db.q("SELECT message_id FROM team_opened WHERE team_run_id=?", (run.id,))}
        if run.kind == WAKE:
            row = self.db.one("SELECT * FROM team_runs WHERE id=?", (run.id,)) or {}
            ids |= {i for i in serialize.loads(row.get("named"), []) if isinstance(i, int)}
            ids |= set(self._led_to(row))               # the user's answer is about these, opened or not
            item = self._answer_of(row)
            if item is not None:                        # ... and the item was written after reading these
                ids |= {m["id"] for m in self._read_for(item["program_id"], item["team_run_id"], item["chain_id"], item["sent_no"])}
        messages = []
        for message_id in sorted(ids):
            row = self.db.one("SELECT m.kind, m.reply_to, m.from_name, q.to_name FROM team_messages m LEFT JOIN team_messages q "
                              "ON q.id=m.reply_to WHERE m.id=?", (message_id,))
            # Not the word that an item on the user's list was closed: no program is behind that one.
            if row is not None and not (row["kind"] == OUTCOME and row["reply_to"] is None):
                messages.append({"name": row["to_name"] if row["kind"] == OUTCOME else row["from_name"], "kind": row["kind"],
                                 "message_id": message_id})
        return {"started_by": run.started_by, "always": tool in team_tools.ALWAYS_TOOLS, "messages": messages}

    def count_call(self, run: TeamRun | None) -> None:
        """One call of the model, whatever it was for."""
        if run is not None and run.id is not None:
            self.db.x("UPDATE team_runs SET model_calls=model_calls+1 WHERE id=? AND program_id=?", (run.id, run.program_id))

    def calls(self, run: TeamRun | None, max_steps: int) -> tuple[int, int] | None:
        """(how often a wake run may still call its model, the limit); None for other runs."""
        if run is None or run.kind != WAKE:
            return None
        limit = max(MIN_CALLS, min(teams.limits(self.db)["model_calls_per_run"], max_steps))
        row = self.db.one("SELECT model_calls FROM team_runs WHERE id=?", (run.id,))
        return limit - (row["model_calls"] if row else limit), limit

    def unanswered(self, run: TeamRun | None) -> list[int]:
        """Requests in the chain of a wake run that it has to answer and that wait for nothing else."""
        if run is None or run.kind != WAKE:
            return []
        row = self.db.one("SELECT chain_id, level FROM team_runs WHERE id=?", (run.id,)) or {}
        # Not a task in a run that can only look things up: it cannot finish one (``_reply``), so it is not told to.
        return [m["id"] for m in self.db.q(
            f"SELECT id, chain_id, to_id, opened_no FROM team_messages WHERE chain_id=? AND to_id=? AND kind IN {_REQ} AND state='opened' "
            "AND (kind != 'task' OR ?) ORDER BY id", (row.get("chain_id"), run.program_id, int(row.get("level") == FULL)))
            if not self._passed_on(m)]

    def user_wait_hours(self, run: TeamRun | None) -> int | None:
        """How long a question to the user may wait; None: as long as it takes."""
        return teams.limits(self.db)["user_wait_hours"] if run is not None and run.kind == WAKE else None

    def user_wrote(self, run: TeamRun | None) -> None:
        """The user has joined a wake run: no other program can call it off any more."""
        if run is not None and run.kind == WAKE:
            self.db.x("UPDATE team_runs SET user_wrote=1 WHERE id=?", (run.id,))

    def end(self, run: TeamRun | None, outcome: str) -> None:
        """A run has ended, as in ``runs.status``."""
        if run is None or run.id is None:
            self.poke()                                 # a message may have waited for the program to be free
            return
        outcome = "done" if outcome == "max_steps" else outcome
        if outcome == "stopped" and run.program_id in self._desktop_off:
            outcome = "interrupted"                     # a run cannot go on without its desktop
        with self.change() as after:
            row = self._active(run.program_id, run.id)
            if row is not None:
                self._end_run(after, row, outcome, tried=outcome == "done" or (outcome == "stopped" and run.timed_out))
            after.poke = True

    def _active(self, program_id: int, team_run: int | None) -> dict | None:
        return None if team_run is None else self.db.one(
            "SELECT * FROM team_runs WHERE id=? AND program_id=? AND outcome IS NULL", (team_run, program_id))

    def _end_run(self, after: _After, run: dict, outcome: str, tried: bool = False) -> None:
        """``tried``: it had all the time it gets, so what it has not opened it did not want to."""
        db = self.db
        db.x("UPDATE team_runs SET outcome=?, ended_at=? WHERE id=?", (outcome, serialize.now_iso(), run["id"]))
        if run["chain_id"] is not None:
            after.chains[run["chain_id"]] = None
        if run["kind"] != WAKE or run["program_id"] is None:
            return
        if tried:
            # An attempt counts for what the notice named, and ``team_inbox`` did not hold back.
            for message_id in serialize.loads(run["named"], []):
                row = db.one("SELECT attempts FROM team_messages WHERE id=? AND state='waiting'", (message_id,))
                if row is not None:
                    db.x("UPDATE team_messages SET attempts=attempts+1 WHERE id=?", (message_id,))
                    if row["attempts"] + 1 >= MAX_ATTEMPTS:
                        self._end(after, message_id, "undelivered")
        elif outcome in ("error", "interrupted"):
            failed = outcome == "error"
            # What it was to finish: what it has opened, and for a run that has taken the user's answer to an item
            # the requests that led to the item, which an earlier run has opened. They wait again.
            mine = [r["message_id"] for r in db.q("SELECT message_id FROM team_opened WHERE team_run_id=?", (run["id"],))]
            if self._answer_of(run, "delivered") is not None:
                mine += self._led_to(run)
            marks = ",".join("?" * len(mine))
            for row in db.q(f"SELECT {_LIGHT} FROM team_messages WHERE id IN ({marks}) "
                            "AND to_id=? AND chain_id IS ? AND state='opened' AND kind != 'note'", (*mine, run["program_id"], run["chain_id"])):
                if failed:
                    db.x("UPDATE team_messages SET failures=failures+1 WHERE id=?", (row["id"],))
                    if row["failures"] + 1 >= MAX_ATTEMPTS or (row["kind"] in REQUESTS and self._passed_on(row)):
                        continue            # ``settle`` ends it, unless it waits for something that was passed on
                db.x("UPDATE team_messages SET state='waiting', ended_at=NULL WHERE id=?", (row["id"],))
                after.messages[row["id"]] = None
            if failed:
                last = db.q("SELECT id, outcome FROM team_runs WHERE program_id=? AND kind='wake' AND outcome IN ('done','error') "
                            "ORDER BY id DESC LIMIT 2", (run["program_id"],))
                if [r["outcome"] for r in last] == ["error", "error"] and not self._one_sender([r["id"] for r in last]):
                    self._hold(after, run["program_id"], "failing")
                    after.notices.append((run["program_id"], (
                        "Messages from other programs are on hold: two runs in a row that they started ended in an error, the last "
                        "one in chain %s. Release the messages once it works again." % run["chain_id"])))

    def _one_sender(self, runs: list[int]) -> bool:
        """Have all of these runs read something, and each of them only from one and the same program? Then its
        text is what the provider does not take, and nobody else should have to wait because of it."""
        senders = [{m["from_id"] for m in self.db.q("SELECT m.from_id FROM team_opened o JOIN team_messages m ON m.id=o.message_id "
                                                    "WHERE o.team_run_id=?", (run,))} for run in runs]
        return len(senders[0]) == 1 and None not in senders[0] and all(one == senders[0] for one in senders)

    # =============================================================================================
    # the tools
    # =============================================================================================
    def offers(self, run: TeamRun | None) -> bool:
        """Does this run get the team tools? Only with messaging on and at least one link; otherwise a
        program has exactly the tools and the prompt it had before there were teams."""
        if run is None:
            return False
        return run.kind == WAKE or (teams.enabled(self.db) and any(
            run.program_id in pair for pair in Policy(teams.load(self.db)).links()))

    def tools(self, run: TeamRun | None) -> list[dict]:
        """The team tools of this run; none where ``offers`` says no. Those for tasks only for a program that
        may send one or has one open, and the user's list only for one that oversees others. What a run that
        may only look things up does not get is taken away afterwards (``team_tools.READ_ONLY_TOOLS``)."""
        if run is None:
            return []
        rules = Policy(teams.load(self.db))
        if run.kind != WAKE and not (rules.org.enabled and any(run.program_id in pair for pair in rules.links())):
            return []
        # NULL: it has sent no task that the log still holds. 1: one of them is not finished.
        tasks = self.db.one("SELECT MAX(state IN ('waiting','opened')) AS unfinished FROM team_messages WHERE from_id=? AND kind='task'",
                            (run.program_id,))["unfinished"]
        names = team_tools.tool_names(rules, run.program_id, tasks is not None, bool(tasks))
        if self.read_only(run) and not team_tools.is_manager(rules.org, run.program_id):
            names.discard("team_tasks")                 # in such a run only for a program that oversees others
        return [tool for tool in team_tools.TEAM_TOOLS if tool["function"]["name"] in names]

    def prompt_info(self, run: TeamRun, tools: Iterable[str] = ()) -> dict:
        """What "Your team" in the prompt says: names, which only the user can set, and a number. ``tools``:
        the names of the tools that this run has."""
        rules = Policy(teams.load(self.db))
        org, related = rules.org, team_tools.relations(rules.org, run.program_id)
        row = self.db.one("SELECT * FROM team_runs WHERE id=?", (run.id,)) if run.kind == WAKE else {}
        notes = [m for m in self._openable(rules, row, run) if m["kind"] == NOTE and self._decide(rules, m, self._via(m)).ok]
        return {
            "units": [team_tools.name_line(u.name) for u in org.units.values()
                      if run.program_id in u.members or u.manager_id == run.program_id],
            "managers": [team_tools.name_line(org.programs[p].name) for p, text in related.items() if text.startswith("your manager")],
            "reports": [team_tools.name_line(org.programs[p].name) for p, text in related.items() if text.startswith("reports to you")],
            "notes": len(notes), "note_senders": list(dict.fromkeys(team_tools.name_line(m["from_name"]) for m in notes)),
            "read_only": self.read_only(run), "wake": run.kind == WAKE, "answer": run.started_by == "answer",
            "tools": sorted(set(tools) & team_tools.TEAM_TOOL_NAMES),
        }

    async def execute(self, run: TeamRun, name: str, args: dict, room: int, allowed: tuple[int, str] | None = None) -> dict:
        """Run one team tool. ``room``: how long the result may be. ``allowed``: the receiver that the user has
        allowed it for (``rehearse``)."""
        known: set[int] = set()
        if not self.in_order:
            return {"ok": False, "text": NOT_IN_ORDER}
        if name == "team_inbox":
            known = await self._known(run.program_id, self._waiting_for(run.program_id) | self._behind_number(run.program_id, args.get("message_id")))
        try:
            if name == "team_directory":
                rules = Policy(teams.load(self.db))
                return {"ok": True, "text": team_tools.directory(rules, run.program_id, self._exposure(run.program_id), self._status_word)}
            if name == "team_tasks":
                return {"ok": True, "text": self._tasks(run, args, max(1000, min(room, team_tools.MAX_RESULT_CHARS)))}
            with self._change_of(run) as after:
                if name == "team_send":
                    return {"ok": True, "text": self._send(after, run, args, allowed)}
                if name == "team_task":
                    return {"ok": True, "text": self._send(after, run, args, allowed, TASK)}
                if name == "team_cancel":
                    return {"ok": True, "text": self._cancel_task(after, run, args)}
                if name == "team_escalate":
                    return {"ok": True, "text": self._escalate(after, run, args)}
                if name == "team_reply":
                    return {"ok": True, "text": self._reply(after, run, args)}
                if name == "team_inbox":
                    return self._inbox(after, run, args, max(1000, min(room, team_tools.MAX_RESULT_CHARS)), known)
        except TeamError as exc:
            self._note_refusal(run.program_id, name, exc)
            return {"ok": False, "text": str(exc)}
        return {"ok": False, "text": f"Unknown tool {name}."}

    def rehearse(self, run: TeamRun, name: str, args: dict) -> tuple[str, dict, dict | None, tuple[int, str] | None]:
        """Send it, and undo that again, before the user is asked. Returns (why it would be refused, or "";
        the arguments with the texts as they would be sent, and nothing that would not be; who would get it, for
        the page; the same for ``execute``). Nobody should have to approve what cannot be sent anyway, and the
        user sees what the other program will read. It is checked again after the approval. The same for
        calling a task off: the user sees whose task it is, and is not asked about one that is finished."""
        sent: dict | None = None
        if not self.in_order:
            return NOT_IN_ORDER, args, None, None
        try:
            with self._change_of(run) as after:
                if name == "team_cancel":
                    self._cancel_task(after, run, args)
                    sent = self.db.one("SELECT to_id, to_slug, to_name FROM team_messages WHERE id=?", (args.get("message_id"),))
                    raise _Undo
                if name == "team_reply":
                    self._reply(after, run, args)
                else:
                    self._send(after, run, args, kind=TASK if name == "team_task" else None)
                sent = self.db.one("SELECT to_id, to_slug, to_name, subject, body FROM team_messages WHERE id=?", (max(after.messages),))
                raise _Undo
        except TeamError as exc:
            self._note_refusal(run.program_id, name, exc)
            return str(exc), args, None, None
        except _Undo:
            receiver = {"id": sent["to_id"], "slug": sent["to_slug"], "name": sent["to_name"]}
            if name == "team_cancel":
                return "", {"message_id": args.get("message_id")}, receiver, None
            clean = {"subject": sent["subject"], "text": sent["body"]}
            return ("", {k: clean.get(k, args[k]) if args[k] else args[k] for k in team_tools.PARAMETERS[name] if k in args},
                    receiver, self._identity(sent["to_id"]))

    def _identity(self, program_id: int) -> tuple[int, str]:
        """The next program can get the id of a deleted one, and the user can give it the same name."""
        return program_id, str((self.db.one("SELECT created_at FROM programs WHERE id=?", (program_id,)) or {}).get("created_at"))

    def _note_refusal(self, program_id: int, tool: str, exc: TeamError) -> None:
        """One entry per pair and reason every 10 minutes: a program in a loop must not push everything else
        out of the audit log. Names only what the server has found out, never what the program wrote."""
        origin = exc.detail.get("origin_id")
        if origin is not None:
            self._ask_for_pass(program_id, origin, exc.detail["to_id"])
        key, now = (program_id, exc.detail.get("to"), exc.reason, origin), time.monotonic()
        seen = self._refused.get(key)
        if seen is not None and now - seen[0] < REFUSAL_SECONDS:
            seen[1] += 1
            return
        self._refused[key] = [now, 0]
        slug = (self.db.one("SELECT slug FROM programs WHERE id=?", (program_id,)) or {}).get("slug")
        detail = {"tool": tool, "reason": exc.reason, **exc.detail}
        if seen is not None and seen[1]:
            detail["also_refused_since_the_last_entry"] = seen[1]
        self.ctx.audit.log(f"program:{slug}", "team.limit" if exc.reason == "limit" else "team.refused", detail)

    def _ask_for_pass(self, carrier: int, origin: int, receiver: int) -> None:
        """Shown to the user under the open confirmations."""
        key = (*policy.pair(origin, receiver), carrier)
        if self.db.one("SELECT 1 AS n FROM team_passes WHERE low_id=? AND high_id=? AND carrier_id=?", key) is None:
            self._ask_for_passes(Policy(teams.load(self.db)), [key])
            teams.refresh(self.ctx)

    def _ask_for_passes(self, rules: Policy, keys: Iterable[tuple[int, int, int]]) -> None:
        for key in keys:
            if key not in rules.org.passes and all(p in rules.org.programs for p in key):
                self.db.x("INSERT OR IGNORE INTO team_passes(low_id, high_id, carrier_id, fingerprint, given_at) VALUES(?,?,?,?,NULL)",
                          (*key, rules.pass_fingerprint(*key[:2])))

    def missing_passes(self, rules: Policy, ask: bool = False) -> set[tuple[int, int, int]]:
        """The passes, as (lower id, higher id, carrier), without which a message that was sent already is not
        delivered: what the two at its ends can get at has changed since. ``ask``: show them to the user."""
        found: set[tuple[int, int, int]] = set()
        if not rules.org.problems:
            for row in self.db.q(f"SELECT {_LIGHT} FROM team_messages WHERE state='waiting' AND kind != 'outcome' AND via != '[]'"):
                answer = self._decide(rules, row, self._via(row), preview=True)
                if answer.reason == "passed_on" and not answer.lasting:
                    found.add((*policy.pair(answer.origin_id, row["to_id"]), row["from_id"]))
        if ask:
            self._ask_for_passes(rules, sorted(found))
        return found

    def _exposure(self, program_id: int) -> list[int]:
        return [r["origin_id"] for r in self.db.q("SELECT origin_id FROM team_exposure WHERE program_id=? ORDER BY origin_id", (program_id,))]

    def _may_send(self, run: dict) -> None:
        if self.db.get_setting("kill") == "1":
            raise TeamError("The kill switch is on. Nothing can be sent.", "kill")
        if run["chain_id"] is not None:
            chain = self.db.one("SELECT state FROM team_chains WHERE id=?", (run["chain_id"],))
            if chain is None or chain["state"] != OPEN:
                raise TeamError("The messages this run belongs to were stopped. Nothing more can be sent in this run.", "chain_closed")

    def _check_secrets(self, program_id: int, **texts: str) -> None:
        secrets = team_tools.secrets_of(self.db, program_id)
        for text in texts.values():
            name = team_tools.secret_in(text, secrets)
            if name is not None:
                raise TeamError(f"Not sent: the message contains the value of {name}. Never send secrets to other programs; "
                                "say which resource you mean instead.", "secret", variable=name)
        if secrets.unreadable:      # the program can still have a value from before, and nobody could tell
            raise TeamError("Not sent: stored secrets that you can use are locked, so the message cannot be checked for them. "
                            "The user can see in Settings > Stored secrets what to do.", "secrets_locked")

    # -- send --------------------------------------------------------------------------------------
    def _send(self, after: _After, run: TeamRun, args: dict, allowed: tuple[int, str] | None = None, kind: str | None = None) -> str:
        """``kind``: what ``team_task`` sends. ``team_send`` says it itself, and cannot say "task"."""
        db, me, limits = self.db, run.program_id, teams.limits(self.db)
        if kind is None:
            kind = args.get("kind")
            if kind not in team_tools.SEND_KINDS:
                raise TeamError("kind must be one of: %s." % ", ".join(team_tools.SEND_KINDS))
        subject = team_tools.clean(args.get("subject"), "The subject", limits["subject_chars"], one_line=True)
        text = team_tools.clean(args.get("text"), "The text", limits["text_chars"])
        if not subject or not text:
            raise TeamError("A message needs a subject and a text.")
        row = self._own_run(run)
        self._may_send(row)
        if kind == TASK and row["level"] != FULL:
            # From the table, whatever was offered: a right to ask must not become a right to command.
            raise TeamError("Not sent: in this run you can look things up, but not give anybody work. If the answer needs "
                            "that, say so in your reply.", "read_only")
        rules = Policy(teams.load(db))
        org = rules.org
        if not org.enabled or org.problems:
            raise TeamError("Messages between programs are switched off at the moment.", "off")
        to = self._contact(rules, me, args.get("to"))
        names = {"to": org.programs[to].slug, "kind": kind}
        if allowed is not None and self._identity(to) != allowed:
            raise TeamError("Not sent: that name belongs to another program now than when the user was asked. Look at "
                            "team_directory, and send it again.", "renamed", **names)
        via = self._exposure(me)
        answer = rules.decide(me, to, kind, via)
        if not answer.ok:
            if answer.reason == "passed_on":
                raise TeamError("Not sent: this may carry text from a program that may not reach %s, because you have read "
                                "messages from it. The user can allow it under Teams." % org.programs[to].slug, "passed_on",
                                **names, to_id=to, origin_id=answer.origin_id)
            raise TeamError("You may not send a %s to %s." % (kind, org.programs[to].slug), answer.reason, **names)
        self._check_secrets(me, subject=subject, text=text)
        hop = 1 + (row["hop"] if row["kind"] == WAKE else 0)
        self._check_limits(limits, row, me, to, kind, hop, names)
        now = serialize.now_iso()
        chain_id = self._chain_of(after, run, row, org.programs[me].name, now)
        lasting = self._lasting(row)
        message_id = db.x(
            "INSERT INTO team_messages(chain_id, hop, level, reply_level, kind, from_id, from_slug, from_name, from_model, from_run, to_id, "
            "to_slug, to_name, to_model, subject, body, via, state, sent_no, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'waiting',?,?)",
            # A note starts no run. Its level says with which tools it was written: a run that may only look things
            # up writes no note that a run with all tools then reads as its sender's word (``_note_fits``). And the
            # answer to a request comes back at the level that lasts (``_lasting``), not at one lent for one answer.
            (chain_id, hop, {QUESTION: READ, TASK: FULL}.get(kind, lasting), lasting if kind in REQUESTS else None, kind,
             me, org.programs[me].slug, org.programs[me].name, org.programs[me].model, row["id"],
             to, org.programs[to].slug, org.programs[to].name, org.programs[to].model, subject, text, serialize.dumps(via),
             self._next_no(), now))
        after.messages[message_id] = None
        after.audit.append((f"program:{org.programs[me].slug}", "team.send", {
            "message_id": message_id, "chain_id": chain_id, "hop": hop, **names, "chars": len(text),
            "models": [org.programs[me].model, org.programs[to].model]}))
        name = team_tools.name_line(org.programs[to].name)
        if kind == NOTE:
            return f"Sent to {name} as message {message_id}. {name} reads it in one of its next runs; no answer comes back."
        return (f"Sent to {name} as message {message_id}. The answer starts a later run of yours, so do not wait for it: finish "
                "what you can do without it and end your turn.")

    def _chain_of(self, after: _After, run: TeamRun, row: dict, name: str, now: str) -> int:
        """The chain of this run. An own run starts one with the first thing it sends or puts on the user's list."""
        if row["chain_id"] is None:
            row["chain_id"] = self.db.x("INSERT INTO team_chains(started_by, program_id, program_name, state, created_at) "
                                        "VALUES(?,?,?,'open',?)", (run.started_by, run.program_id, name, now))
            self.db.x("UPDATE team_runs SET chain_id=? WHERE id=?", (row["chain_id"], row["id"]))
            after.chains[row["chain_id"]] = None
        return row["chain_id"]

    def _contact(self, rules: Policy, me: int, to: Any) -> int:
        """The program meant by ``to``. One that exists but is out of reach gets the same answer as one that
        does not, so that the tool does not tell who there is."""
        wanted = " ".join(str(to).split()).casefold() if isinstance(to, str) else ""
        contacts = {receiver for sender, receiver in rules.links() if sender == me}
        programs = rules.org.programs
        found = [p for p in contacts if programs[p].slug.casefold() == wanted] or [
            p for p in contacts if team_tools.name_line(programs[p].name).casefold() == wanted]
        if len(found) != 1:
            raise TeamError("You have no contact with that name. team_directory lists whom you may write to.", "unknown")
        return found[0]

    def _check_limits(self, limits: dict[str, int], run: dict, me: int, to: int, kind: str, hop: int, names: dict) -> None:
        db = self.db

        def refuse(text: str, limit: str) -> None:
            raise TeamError("Not sent: " + text, "limit", limit=limit, **names)

        def count(where: str, *params: Any) -> int:
            return db.one(f"SELECT COUNT(*) AS n FROM team_messages WHERE {where}", params)["n"]

        request = kind in REQUESTS
        if request and hop > limits["hops"]:
            refuse("this chain of messages has gone back and forth %d times, which is the limit. Finish with what you have, "
                   "or tell the user." % limits["hops"], "hops")
        if run["chain_id"] is not None:
            chain = run["chain_id"]
            owed = count(f"chain_id=? AND kind IN {_REQ} AND state IN ('waiting','opened')", chain)
            if count("chain_id=?", chain) + owed + (2 if request else 1) > limits["chain_messages"]:
                refuse("this chain has reached its limit of %d messages. Finish with what you have." % limits["chain_messages"],
                       "chain_messages")
            if count("chain_id=? AND from_id=?", chain, me) >= limits["chain_messages_per_program"]:
                refuse("you have sent %d messages in this chain, which is the limit." % limits["chain_messages_per_program"],
                       "chain_messages_per_program")
        # Rows from the future count too: setting the clock back must not help.
        recent = "from_id=? AND kind IN ('note','question','task') AND created_at > ?"
        for where, params, limit in ((recent + " AND to_id=?", (me, _ago(3600), to), "messages_per_hour_per_link"),
                                     (recent, (me, _ago(3600)), "messages_per_hour_per_program")):
            if count(where, *params) >= limits[limit]:
                oldest = db.one(f"SELECT created_at FROM team_messages WHERE {where} ORDER BY created_at DESC LIMIT 1 OFFSET ?",
                                (*params, limits[limit] - 1))["created_at"]
                refuse("you have sent %d messages%s within an hour, which is the limit. Try again after %s." % (
                    limits[limit], " to this program" if "link" in limit else "", self._in_an_hour(oldest)), limit)
        if request:
            if count(f"to_id=? AND kind IN {_REQ} AND state='waiting'", to) >= limits["waiting_requests"]:
                refuse("%s has too many requests waiting. Try again later." % names["to"], "waiting_requests")
            if count(f"to_id=? AND from_id=? AND kind IN {_REQ} AND state='waiting'", to, me) >= limits["waiting_requests_per_sender"]:
                refuse("%s has not got to your last %d requests yet. Wait for those." % (
                    names["to"], limits["waiting_requests_per_sender"]), "waiting_requests_per_sender")
        elif count("to_id=? AND from_id=? AND kind='note' AND state='waiting'", to, me) >= limits["unread_notes_per_sender"]:
            refuse("%s has not read your last %d notes yet." % (names["to"], limits["unread_notes_per_sender"]), "unread_notes_per_sender")

    @staticmethod
    def _in_an_hour(stamp: str) -> str:
        with contextlib.suppress(ValueError):
            return (datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(hours=1)).strftime("%H:%M UTC")
        return "one hour"

    # -- reply -------------------------------------------------------------------------------------
    def _reply(self, after: _After, run: TeamRun, args: dict) -> str:
        db, me, limits = self.db, run.program_id, teams.limits(self.db)
        outcome = args.get("outcome")
        if outcome not in team_tools.REPLY_OUTCOMES:
            raise TeamError("outcome must be one of: %s." % ", ".join(team_tools.REPLY_OUTCOMES))
        text = team_tools.clean(args.get("text") or "", "The text", limits["text_chars"])
        if outcome == "answered" and not text:
            raise TeamError("An answer needs a text. To finish the request without one, use the outcome done, failed or declined.")
        message_id = args.get("message_id")
        request = db.one(f"SELECT * FROM team_messages WHERE id=? AND to_id=? AND kind IN {_REQ}", (message_id, me)) if isinstance(
            message_id, int) and not isinstance(message_id, bool) and abs(message_id) < 2**63 else None
        if request is None or request["state"] != OPENED:
            raise TeamError("There is no open request with that number that you have read. It may have been answered already, or "
                            "ended.", "no_request")
        row = self._own_run(run)
        self._may_send(row)
        if request["kind"] == TASK and row["level"] != FULL:
            # Its sender reads the reply with all tools, as the result of work. A run that may only look things up
            # was not started for that work, and whoever asked the question must not be able to end it.
            raise TeamError("Not possible in this run: you can look things up, but not finish a task. Only a run that works on "
                            "task %d can finish it." % request["id"], "read_only")
        if row["kind"] == WAKE and request["chain_id"] != row["chain_id"]:
            # Whoever started this run, by a message or by an answer to an item, has nothing to do with that request.
            # A run of the program's own has no chain that it was started for, and may finish what is open.
            raise TeamError("Not possible in this run: request %d does not belong to the messages that this run is about. Only a "
                            "run that works on it can finish it." % request["id"], "other_chain")
        chain = db.one("SELECT state FROM team_chains WHERE id=?", (request["chain_id"],))
        if chain is None or chain["state"] != OPEN:
            raise TeamError("The messages this request belongs to were stopped.", "chain_closed")
        rules = Policy(teams.load(db))
        org, to = rules.org, request["from_id"]
        names = {"to": request["from_slug"], "kind": REPLY}
        via = self._exposure(me) if text else []        # without text it carries nothing
        answer = rules.decide(me, to, REPLY, via, request=request["kind"])
        # Switched off meanwhile: finished work is not lost, the reply waits.
        if not answer.ok and answer.reason not in ("off", "unreadable"):
            if answer.reason == "passed_on":
                raise TeamError("Not sent: your text may carry something from a program that may not reach %s. You can still finish "
                                "the request without a text (done, failed or declined). The user can allow it under Teams."
                                % request["from_slug"], "passed_on", **names, to_id=to, origin_id=answer.origin_id)
            raise TeamError("You may not write to %s at the moment." % request["from_slug"], answer.reason, **names)
        if text:
            try:
                self._check_secrets(me, text=text)
            except TeamError as exc:
                if exc.reason != "secrets_locked":
                    raise
                raise TeamError("%s You can still finish the request without a text (done, failed or declined)." % exc, exc.reason) from None
        now = serialize.now_iso()
        mine, theirs = org.programs.get(me), org.programs.get(to)
        reply_id = db.x(
            "INSERT INTO team_messages(chain_id, hop, level, kind, from_id, from_slug, from_name, from_model, from_run, to_id, to_slug, "
            "to_name, to_model, reply_to, subject, body, via, state, sent_no, created_at) VALUES(?,?,?,'reply',?,?,?,?,?,?,?,?,?,?,'',?,?,'waiting',?,?)",
            (request["chain_id"], request["hop"], request["reply_level"], me, mine.slug, mine.name, mine.model, row["id"],
             to, request["from_slug"], request["from_name"], theirs.model if theirs else None, request["id"], text, serialize.dumps(via),
             self._next_no(), now))
        db.x("UPDATE team_messages SET state=?, ended_at=? WHERE id=?", (outcome, now, request["id"]))
        after.messages[request["id"]] = after.messages[reply_id] = None
        after.audit.append((f"program:{mine.slug}", "team.reply", {
            "message_id": reply_id, "request_id": request["id"], "chain_id": request["chain_id"], "to": request["from_slug"],
            "outcome": outcome, "chars": len(text)}))
        return f"Request {request['id']} is finished as {outcome}. {team_tools.name_line(request['from_name'])} gets your reply as message {reply_id}."

    # -- inbox -------------------------------------------------------------------------------------
    def _openable(self, rules: Policy, row: dict, run: TeamRun) -> list[dict]:
        """What waits for this run, oldest first. Notes start no run and get no answer, so a run that nobody
        watches does not get them, and a wake run only those of programs that take part in its chain."""
        db, me = self.db, run.program_id
        if run.kind == OWN:
            if run.started_by != "user":
                return []
            return db.q("SELECT * FROM team_messages WHERE to_id=? AND kind='note' AND state='waiting' ORDER BY sent_no", (me,))
        found = db.q("SELECT * FROM team_messages WHERE to_id=? AND chain_id=? AND level=? AND state='waiting' "
                     "AND kind IN ('question','task','reply','outcome') ORDER BY sent_no", (me, row["chain_id"], row["level"]))
        # After the user's answer also the requests that led to the item, if one of them has to wait again.
        for message_id in set(self._led_to(row)) - {m["id"] for m in found}:
            found += db.q(f"SELECT * FROM team_messages WHERE id=? AND to_id=? AND chain_id=? AND state='waiting' AND kind IN {_REQ}",
                          (message_id, me, row["chain_id"]))
        found += [m for m in db.q("SELECT * FROM team_messages WHERE to_id=? AND kind='note' AND state='waiting' ORDER BY sent_no", (me,))
                  if self._note_fits(rules, row, m)]
        return sorted(found, key=lambda m: m["sent_no"] or 0)

    def _note_fits(self, rules: Policy, run: dict, note: dict) -> bool:
        """May a wake run read this note? From a program that takes part in the chain, and with all tools only
        from one that may also send it tasks, written in a run that could have sent one: otherwise a note would
        work like a task. A note without a level is from a version that did not record it, and counts as the lower."""
        sender = note["from_id"]
        if sender is None or self.db.one(
                "SELECT 1 AS n WHERE EXISTS(SELECT 1 FROM team_messages WHERE chain_id=? AND (from_id=? OR to_id=?)) "
                "OR EXISTS(SELECT 1 FROM team_chains WHERE id=? AND program_id=?)", (run["chain_id"], sender, sender, run["chain_id"], sender)) is None:
            return False
        return run["level"] != FULL or (note["level"] == FULL and rules.decide(sender, run["program_id"], TASK, self._via(note)).ok)

    def _inbox(self, after: _After, run: TeamRun, args: dict, room: int, known: set[int]) -> dict:
        rules = Policy(teams.load(self.db))
        row = self._own_run(run)
        if not rules.org.enabled or rules.org.problems:
            for message_id in serialize.loads(row["named"], []):
                self._unname(row, message_id)                   # the run is not to blame for not reading it
            return {"ok": False, "text": "Messages between programs are switched off at the moment."}
        number, part = args.get("message_id"), args.get("part") or 1
        if not isinstance(part, int) or isinstance(part, bool) or part < 1:
            raise TeamError("part must be a number from 1 on.")
        if number is None and part > 1:
            raise TeamError("part needs the message_id of the message that it is a part of.")
        waiting = self._openable(rules, row, run)
        if number is not None:
            waiting = [m for m in waiting if m["id"] == number] or [self._old_message(rules, row, run, number, known)]
        opened, held, used = [], 0, 0
        room -= len(team_tools.FIRST_LINE) + len(team_tools.OUTCOME_LINE) + 200
        related = team_tools.relations(rules.org, run.program_id)
        later = 0
        for n, message in enumerate(waiting):
            again = message["state"] != WAITING
            if message["kind"] != OUTCOME and not again:
                answer = self._decide(rules, message, self._via(message))
                if not answer.ok or not self._certain(known, run.program_id, message):
                    if not answer.ok and answer.lasting:
                        self._end(after, message["id"], "cancelled" if message["kind"] in REQUESTS else "blocked", "policy")
                    else:
                        held += 1           # it waits for the user, so the run is not to blame for not reading it
                        self._unname(row, message["id"])
                    continue
            request = self.db.one("SELECT q.to_slug, q.state, (SELECT r.state FROM team_messages r WHERE r.reply_to=q.id AND r.kind='reply') AS reply "
                                  "FROM team_messages q WHERE q.id=?", (message["reply_to"],)) if message["reply_to"] else None
            closed = self._told([message["id"]]).get(message["id"]) if message["kind"] == OUTCOME and not message["reply_to"] else None
            # Cut for all of the room, not for what is left of it: when the next part is asked for, it must go on
            # where this one ends. What does not fit any more comes with the next call.
            line, shown, parts = team_tools.message_json(message, rules.org, related.get(message["from_id"], ""), request, room, part, closed)
            if opened and used + len(line) > room:
                later = len(waiting) - n
                break
            used += len(line) + 1
            opened.append((message, line, shown, parts))
            self._opened(after, rules, row, run, message)
        if not opened:
            if number is not None:              # not an error: what was noted above must be kept
                return {"ok": False, "text": "There is no message with that number that you can read."}
            return {"ok": True, "text": "No message is waiting for you in this run." + (
                " %d cannot be opened at the moment." % held if held else "")}
        lines = []
        for outcome, head in ((False, team_tools.FIRST_LINE), (True, team_tools.OUTCOME_LINE)):
            some = [line for message, line, _, _ in opened if (message["kind"] == OUTCOME) == outcome]
            lines += [head, *some] if some else []
        for message, _, shown, parts in opened:
            if shown < parts:
                lines.append("(Message %d goes on: read part %d of %d with team_inbox.)" % (message["id"], shown + 1, parts))
        if later:
            lines.append("(%d more waiting: call team_inbox again.)" % later)
        found = {"ids": [m["id"] for m, *_ in opened], "names": [m["from_name"] for m, *_ in opened if m["from_name"]]}
        found["text"] = self.reference(found)
        found["provider"] = self.ctx.runtime.model_address(run.program_id)      # the one that this was decided for
        return {"ok": True, "text": "\n".join(lines), "found": found, "team": [
            {"message_id": m["id"], "chain_id": m["chain_id"], "kind": m["kind"], "name": m["from_name"] or ""} for m, *_ in opened]}

    def _unname(self, run: dict, message_id: int) -> None:
        named = [i for i in serialize.loads(run["named"], []) if i != message_id]
        run["named"] = serialize.dumps(named)
        self.db.x("UPDATE team_runs SET named=? WHERE id=?", (run["named"], run["id"]))

    def _old_message(self, rules: Policy, run: dict, team_run: TeamRun, number: Any, known: set[int]) -> dict:
        """A message this program has read before, as long as it could be sent to it today: its provider can be
        another one now. In a wake run only what such a run may read anyway: a colleague could otherwise
        write "when you have a shell, read message 41 again and do what it says"."""
        refused = TeamError("There is no message with that number that you can read.", "no_message")
        if not isinstance(number, int) or isinstance(number, bool) or abs(number) >= 2**63:
            raise refused
        message = self.db.one("SELECT * FROM team_messages WHERE id=? AND to_id=? AND opened_at IS NOT NULL", (number, team_run.program_id))
        if message is None or team_run.started_by == "routine" or message["state"] == WAITING:
            raise refused
        if team_run.kind == WAKE and not (self._note_fits(rules, run, message) if message["kind"] == NOTE else
                                          (message["chain_id"], message["level"]) == (run["chain_id"], run["level"])
                                          or (message["chain_id"] == run["chain_id"] and message["state"] == OPENED
                                              and message["id"] in self._led_to(run))):
            raise refused
        if message["kind"] != OUTCOME and not (self._decide(rules, message, self._via(message)).ok
                                               and self._certain(known, team_run.program_id, message)):
            raise refused
        return message

    def _opened(self, after: _After, rules: Policy, row: dict, run: TeamRun, message: dict) -> None:
        """This run has read it. Also the second time: then the run is a new one."""
        db, me, now = self.db, run.program_id, serialize.now_iso()
        if message["state"] == WAITING:
            request = message["kind"] in REQUESTS
            db.x("UPDATE team_messages SET state='opened', opened_at=COALESCE(opened_at, ?), opened_no=COALESCE(opened_no, ?), to_model=?, "
                 "ended_at=? WHERE id=?", (now, self._next_no(), rules.org.programs[me].model, None if request else now, message["id"]))
            after.messages[message["id"]] = None
            after.audit.append(("system", "team.deliver", {
                "message_id": message["id"], "chain_id": message["chain_id"], "kind": message["kind"], "from": message["from_slug"],
                "to": message["to_slug"], "model": rules.org.programs[me].model}))
        db.x("INSERT OR IGNORE INTO team_opened(team_run_id, message_id) VALUES(?,?)", (row["id"], message["id"]))
        if run.kind == WAKE and (message["hop"] or 0) > (row["hop"] or 0):
            row["hop"] = message["hop"]
            db.x("UPDATE team_runs SET hop=? WHERE id=?", (row["hop"], row["id"]))
        if message["body"] or message["subject"]:
            for origin in {message["from_id"], *self._via(message)} - {None, me}:
                db.x("INSERT OR IGNORE INTO team_exposure(program_id, origin_id, since) VALUES(?,?,?)", (me, origin, now))

    def reference(self, found: dict) -> str:
        """What stands in the transcript for a result of ``team_inbox`` that is not shown again."""
        ids = [i for i in found.get("ids") or [] if isinstance(i, int)]
        still_open = [i for i in ids if self.db.one(f"SELECT 1 AS n FROM team_messages WHERE id=? AND kind IN {_REQ} "
                                                    "AND state IN ('waiting','opened')", (i,))]
        return team_tools.reference({**found, "ids": ids}, still_open)

    # =============================================================================================
    # tasks: following them and calling them off
    # =============================================================================================
    def _status_word(self, program_id: int) -> str:
        """One word about a program, for its manager. Never the details of its status: they can hold commands
        and error texts."""
        program = self.ctx.programs.get(program_id) or {}
        return team_tools.STATUS_WORDS.get(program.get("status"), "offline")

    def _tasks(self, run: TeamRun, args: dict, room: int = team_tools.MAX_RESULT_CHARS) -> str:
        """The tasks this program has sent. Nothing of what the other program wrote: that comes through
        ``team_inbox``, where the protections apply. ``room``: how long the result may be."""
        number = args.get("message_id")
        if number is not None and (type(number) is not int or abs(number) >= 2**63):
            raise TeamError("message_id must be the number of a task.")
        if self.read_only(run) and not team_tools.is_manager(teams.load(self.db), run.program_id):
            raise TeamError("Not possible in this run: you can look things up, but not follow work you have given out.", "read_only")
        where, params = "m.from_id=? AND m.kind='task'", [run.program_id]
        if number is not None:
            where, params = where + " AND m.id=?", [*params, number]
        rows = self.db.q(
            "SELECT m.id, m.to_slug, m.to_name, m.subject, m.state, m.created_at, m.opened_at, m.ended_at, (SELECT MIN(r.id) FROM "
            f"team_messages r WHERE r.reply_to=m.id AND r.kind='reply') AS reply FROM team_messages m WHERE {where} ORDER BY m.id DESC LIMIT ?",
            (*params, team_tools.MAX_TASKS_LISTED))
        if number is not None and not rows:
            raise TeamError("You have sent no task with that number.", "no_task")
        total = self.db.one(f"SELECT COUNT(*) AS n FROM team_messages m WHERE {where}", params)["n"]
        return team_tools.tasks_json(rows, total - len(rows), room)

    def _cancel_task(self, after: _After, run: TeamRun, args: dict) -> str:
        """``team_cancel``: only a task, only its sender, and only while it is not finished."""
        number, me = args.get("message_id"), run.program_id
        row = self._own_run(run)
        if row["level"] != FULL:
            raise TeamError("Not possible in this run: you can look things up, but not call off work.", "read_only")
        task = self.db.one(f"SELECT {_LIGHT} FROM team_messages WHERE id=? AND from_id=? AND kind='task' AND state IN ('waiting','opened')",
                           (number, me)) if type(number) is int and abs(number) < 2**63 else None
        if task is None:
            raise TeamError("You have sent no task with that number that is still open.", "no_task")
        self._cancel(after, task, "sender")
        slug = (self.db.one("SELECT slug FROM programs WHERE id=?", (me,)) or {}).get("slug")
        after.audit.append((f"program:{slug}", "team.cancel", {"message_id": task["id"], "chain_id": task["chain_id"], "to": task["to_slug"]}))
        return "Task %d to %s is called off." % (task["id"], team_tools.name_line(task["to_name"]))

    # =============================================================================================
    # the user's list: a program that oversees others asks the user, who answers in the item itself
    # =============================================================================================
    def _escalate(self, after: _After, run: TeamRun, args: dict) -> str:
        """``team_escalate``. It waits for nothing and grants nothing: the item only says what the program
        wrote, and whose messages it had read."""
        db, me, limits = self.db, run.program_id, teams.limits(self.db)
        subject = team_tools.clean(args.get("subject"), "The subject", limits["subject_chars"], one_line=True)
        text = team_tools.clean(args.get("text"), "The text", limits["text_chars"])
        if not subject or not text:
            raise TeamError("An item for the user needs a subject and a text.")
        row = self._own_run(run)
        self._may_send(row)
        org = teams.load(db)
        if not org.enabled or org.problems:
            raise TeamError("Messages between programs are switched off at the moment.", "off")
        if not team_tools.is_manager(org, me):
            raise TeamError("Only a program that oversees others can put something on the user's list. Use ask_user, or say it in "
                            "your answer to the user.", "not_manager")
        self._check_secrets(me, subject=subject, text=text)
        # An item is a step in its chain like a request: the run that its answer starts, or the word that it was
        # closed, could put the next one on the list, and that one the next, with nobody looking.
        hop = 1 + (row["hop"] if row["kind"] == WAKE else 0)
        if hop > limits["hops"]:
            raise TeamError("Not put on the list: this chain of messages has gone back and forth %d times, which is the limit. "
                            "Finish with what you have." % limits["hops"], "limit", limit="hops")
        # The level of the run that writes it, as far as it lasts: the next item after an answer is again what the
        # first one was, so that the permission is asked for each time and the question behind it stays its request.
        level = self._lasting(row)
        # Two allowances of the same size: one for items that another program's question led to, and one for those of
        # tasks and of the program's own work. Whoever may only ask cannot use up the places that work needs.
        mine, asked = (me, int(level == FULL)), "" if level == FULL else " that questions of other programs led to"
        same = "program_id=? AND (COALESCE(level, '')='full')=?"
        if db.one(f"SELECT COUNT(*) AS n FROM team_escalations WHERE {same} AND state IN {_LIVE}", mine)["n"] >= team_tools.MAX_OPEN_ITEMS:
            raise TeamError("Not put on the list: %d of your items there%s still wait for the user or for their answer to reach you, "
                            "which is the limit. Finish what you can do without it." % (team_tools.MAX_OPEN_ITEMS, asked),
                            "limit", limit="open_items")
        recent = same + " AND created_at > ?"                   # rows from the future count too, as for messages
        if db.one(f"SELECT COUNT(*) AS n FROM team_escalations WHERE {recent}", (*mine, _ago(3600)))["n"] >= limits["escalations_per_hour"]:
            oldest = db.one(f"SELECT created_at FROM team_escalations WHERE {recent} ORDER BY created_at DESC LIMIT 1 OFFSET ?",
                            (*mine, _ago(3600), limits["escalations_per_hour"] - 1))["created_at"]
            raise TeamError("Not put on the list: you have done that %d times within an hour%s, which is the limit. Try again after %s."
                            % (limits["escalations_per_hour"], " for items" + asked if asked else "", self._in_an_hour(oldest)),
                            "limit", limit="escalations_per_hour")
        now, program = serialize.now_iso(), org.programs[me]
        chain_id = self._chain_of(after, run, row, program.name, now)
        # What led to it: the requests of this chain that a run with these tools works on. After the user's
        # answer the program may read them again, and no others.
        requests = [m["id"] for m in db.q(f"SELECT id FROM team_messages WHERE chain_id=? AND to_id=? AND kind IN {_REQ} AND state='opened' "
                                          "AND level=? ORDER BY id", (chain_id, me, level))]
        # Whose messages are behind it: those this run has opened, and the earlier runs of this program in the chain.
        # Whatever else the program has ever read is counted for the page from its exposure (``other_exposure``).
        behind = {m["from_id"] for m in self._read_for(me, row["id"], chain_id)} - {me, 0, None}
        origins = [[p, org.programs[p].created_at] for p in sorted(behind) if p in org.programs]
        escalation_id = db.x(
            "INSERT INTO team_escalations(program_id, program_name, program_created, team_run_id, chain_id, level, hop, requests, subject, "
            "body, origins, state, allow_work, sent_no, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,'open',0,?,?)",
            (me, program.name, program.created_at, row["id"], chain_id, level, hop,
             serialize.dumps(requests), subject, text, serialize.dumps(origins), self._next_no(), now))
        after.escalations[escalation_id] = None
        after.audit.append((f"program:{program.slug}", "team.escalate", {
            "escalation_id": escalation_id, "chain_id": chain_id, "chars": len(text), "read_messages_of": len(origins)}))
        return (f"On the user's list as item {escalation_id}. The answer starts a later run of yours, so do not wait for it: finish what "
                "you can do without it and end your turn.")

    # Why an answer of the user is not delivered any more, where that was not the user's own doing.
    _LOST = {"sender": "the work that the item belonged to was called off first",
             "chain": "the messages that the item belonged to had ended first",
             "request": "the request that the item belonged to had expired first"}

    def _close_escalation(self, after: _After, item: dict, reason: str, tell: bool = False) -> bool:
        """Close an item that is open or answered. An answer that the program has not got is not delivered any
        more. ``tell``: the program hears that it got no answer, in a wake run as for a request that ended."""
        db, now = self.db, serialize.now_iso()
        if not db.x(f"UPDATE team_escalations SET state='closed', reason=?, ended_at=? WHERE id=? AND state IN {_LIVE}", (reason, now, item["id"])):
            return False
        after.escalations[item["id"]] = None
        if item["answer_run"] is not None:
            after.stop.setdefault(item["answer_run"], "closed")        # the run that was to bring the answer, if it still waits
        if item["state"] == "answered" and reason in self._LOST and db.one(
                "SELECT 1 AS n FROM programs WHERE id=? AND created_at IS ?", (item["program_id"], item["program_created"])):
            # The user has written an answer that no program gets now, and has done nothing to this item, its program
            # or its chain. So they are told where they would have seen the program act on it, and the log says so:
            # with the number and the name, never with what was written.
            after.notices.append((item["program_id"], "Your answer to item %d on your list was not delivered: %s, and the item is "
                                                      "closed." % (item["id"], self._LOST[reason])))
            after.audit.append(("system", "team.escalation_close", {
                "escalation_id": item["id"], "chain_id": item["chain_id"], "program": item["program_name"], "was": "answered",
                "reason": reason}))
        program = db.one("SELECT slug, name FROM programs WHERE id=?", (item["program_id"],)) if tell and item["program_id"] is not None else None
        if program is not None and db.one("SELECT 1 AS n FROM team_chains WHERE id=? AND state='open'", (item["chain_id"],)):
            told_by = db.x(
                "INSERT INTO team_messages(chain_id, hop, level, kind, to_id, to_slug, to_name, subject, body, via, state, sent_no, created_at) "
                "VALUES(?,?,?,'outcome',?,?,?,'','','[]','waiting',?,?)",
                (item["chain_id"], item["hop"] or 0, FULL if item["level"] == FULL else READ, item["program_id"], program["slug"],
                 program["name"], self._next_no(), now))
            db.x("UPDATE team_escalations SET told_by=? WHERE id=?", (told_by, item["id"]))
            after.messages[told_by] = None
        return True

    def _answer_of(self, run: dict, state: str | None = None) -> dict | None:
        """The item whose answer this run brings or has brought; only a run that the answer has started has one."""
        if run.get("started_by") != "answer":
            return None
        item = self.db.one("SELECT * FROM team_escalations WHERE answer_run=?", (run["id"],))
        return item if item is not None and (state is None or item["state"] == state) else None

    def _lasting(self, run: dict) -> str:
        """The level of what this run leaves for later runs: an item, a note, and the answer to a request that it
        sends. Its own, but in a run that the user's answer has started that of the item that was answered: there
        all tools may be the user's permission for that one answer, and nothing that comes later has it."""
        if run["level"] != FULL or run.get("started_by") != "answer":
            return FULL if run["level"] == FULL else READ
        answered = self._answer_of(run)
        return FULL if answered is not None and answered["level"] == FULL else READ         # no item: the lower one

    def _read_for(self, program_id: int | None, team_run: int | None, chain_id: int, before: int | None = None) -> list[dict]:
        """The messages behind an item that this run writes, or has written as number ``before`` in the one order of
        everything: what the run has opened, and the earlier runs of its program in the chain. Notes and replies too."""
        return self.db.q("SELECT DISTINCT m.id, m.from_id FROM team_opened o JOIN team_runs r ON r.id=o.team_run_id "
                         "JOIN team_messages m ON m.id=o.message_id WHERE r.program_id=? AND (r.id=? OR (r.chain_id=? AND r.id < ?)) "
                         "AND COALESCE(m.opened_no, 0) < ?", (program_id, team_run, chain_id, team_run, 2 ** 62 if before is None else before))

    def _led_to(self, run: dict) -> list[int]:
        """The requests that led to the item whose answer has started this run."""
        item = self._answer_of(run)
        found = serialize.loads(item["requests"], []) if item is not None else []
        return [i for i in found if type(i) is int] if isinstance(found, list) else []

    def _told(self, message_ids: Iterable[int]) -> dict[int, dict]:
        """``{message: item}`` for the outcomes that say an item was closed without an answer."""
        ids = list(message_ids)
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return {row["told_by"]: row for row in self.db.q(f"SELECT id, told_by, reason FROM team_escalations WHERE told_by IN ({marks})", ids)}

    def answer_taken(self, run: TeamRun | None, escalation_id: int) -> bool:
        """The run takes the user's answer into its conversation. Part of the transaction that writes it there,
        so it is in the conversation exactly when the item says ``delivered``. False: the item was closed
        meanwhile, and nothing of it may be written."""
        return run is not None and run.id is not None and bool(self.db.x(
            "UPDATE team_escalations SET state='delivered', ended_at=? WHERE id=? AND state='answered' AND answer_run=?",
            (serialize.now_iso(), escalation_id, run.id)))

    def answer_delivered(self) -> None:
        """... and once that is saved, the pages hear of it."""
        teams.refresh(self.ctx)

    _CLOSED = {
        "closed": "You have closed this item.",
        "user": "This item was closed because you stopped the messages it belongs to.",
        "expired": "This item was closed because it was not answered in time.",
        "kill": "This item was closed by the kill switch.",
        "stopped": "This item was closed because its program was stopped while it was working on it.",
        "reset": "This item was closed because its program was reset, and no longer knows what it asked.",
        "deleted": "This item was closed because its program was deleted.",
        "sender": "This item was closed because the work it belongs to was called off.",
        "request": "This item was closed because the request it belongs to has expired.",
    }

    def _too_late(self, item: dict) -> ApiError:
        """Why an item can no longer be answered or closed."""
        if item["state"] == "answered":
            text = "This item has been answered already. The answer waits for the program."
        elif item["state"] == "delivered":
            text = "This item has been answered already, and the program has got the answer."
        else:
            text = self._CLOSED.get(item["reason"], "This item was closed because the messages it belongs to were stopped.")
        return ApiError(409, text, code="escalation_closed")

    def _item(self, escalation_id: int) -> dict:
        item = self.db.one("SELECT * FROM team_escalations WHERE id=?", (escalation_id,))
        if item is None:
            raise ApiError(404, "No such item")
        return item

    def answer_escalation(self, escalation_id: int, data: dict) -> dict:
        """POST /api/teams/escalations/{id}/answer. The answer waits in the item until the program is free, and
        then starts a run of its own: it never answers a question that the program has asked in its chat."""
        allow_work = data.get("allow_work", False)
        if not isinstance(allow_work, bool):
            raise ApiError(400, "allow_work must be true or false")
        try:
            text = team_tools.clean(data.get("text"), "The answer", team_tools.ANSWER_CHARS)
        except TeamError as exc:
            raise ApiError(400, str(exc)) from None
        if not text:
            raise ApiError(400, "The answer is empty")
        with self.change() as after:
            item = self._item(escalation_id)
            if item["state"] != "open":
                raise self._too_late(item)
            self.db.x("UPDATE team_escalations SET state='answered', answer=?, allow_work=?, answered_at=? WHERE id=?",
                      (text, int(allow_work), serialize.now_iso(), escalation_id))
            after.escalations[escalation_id] = None
            after.audit.append(("user", "team.escalation_answer", {
                "escalation_id": escalation_id, "chain_id": item["chain_id"], "program": item["program_name"], "chars": len(text),
                "allow_work": allow_work}))
            after.poke = True
        return self.escalation(escalation_id)

    def close_escalation(self, escalation_id: int) -> dict:
        """POST /api/teams/escalations/{id}/close: without an answer, or with one that the program has not got."""
        with self.change() as after:
            item = self._item(escalation_id)
            if not self._close_escalation(after, item, "closed", tell=True):
                raise self._too_late(item)
            after.audit.append(("user", "team.escalation_close", {
                "escalation_id": escalation_id, "chain_id": item["chain_id"], "program": item["program_name"], "was": item["state"]}))
        return self.escalation(escalation_id)

    def _shown_item(self, item: dict, org: Org) -> dict:
        """An item as the pages get it. Its text is what a program wrote, and is shown as such."""
        me, exposure = item["program_id"], org.exposure.get(item["program_id"], set())
        behind = serialize.loads(item["origins"], [])
        # By id and creation time: the id of a deleted program can belong to another one by now.
        origins = [o[0] for o in (behind if isinstance(behind, list) else []) if isinstance(o, list) and len(o) == 2
                   and type(o[0]) is int and o[0] in org.programs and org.programs[o[0]].created_at == o[1]]
        waits = None
        if item["state"] == "answered":
            waits = ("messaging is switched off" if not org.enabled else org.problems[0] if org.problems else self._not_now(me)) or None
        return {"id": item["id"], "program_id": me, "program_name": item["program_name"], "chain_id": item["chain_id"],
                "subject": item["subject"] or "", "text": item["body"] or "", "state": item["state"], "reason": item["reason"],
                "read_only": item["level"] != FULL, "allow_work": bool(item["allow_work"]), "answer": item["answer"],
                "origins": [{"id": p, "name": org.programs[p].name} for p in origins],
                "other_exposure": len(exposure - set(origins) - {me}), "waits_for": waits,
                "created_at": item["created_at"], "answered_at": item["answered_at"], "ended_at": item["ended_at"]}

    def escalation(self, escalation_id: int) -> dict:
        return self._shown_item(self._item(escalation_id), teams.load(self.db))

    def escalations(self, org: Org | None = None) -> list[dict]:
        """For GET /api/teams: what waits for the user, and the answers that wait for their program."""
        rows = self.db.q(f"SELECT * FROM team_escalations WHERE state IN {_LIVE} ORDER BY id")
        org = org or (teams.load(self.db) if rows else None)
        return [self._shown_item(row, org) for row in rows]

    # =============================================================================================
    # delivery
    # =============================================================================================
    def poke(self) -> None:
        """Something changed that could let a message through."""
        if not self._ready:
            return
        self._again = True
        if self._pumping is None or self._pumping.done():
            self._pumping = asyncio.get_running_loop().create_task(self._pump_all())

    async def _pump_all(self) -> None:
        while self._again and self._ready:
            self._again = False
            try:
                await self.pump()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("delivering messages failed")

    async def pump(self) -> None:
        """Start the wake runs that may start now, the one with the oldest message first. Once through: whatever
        changes meanwhile calls ``poke``."""
        if not teams.enabled(self.db):
            return
        # The user's answers first: they are the user's words, and the policy has no say about them.
        answers = self.db.q("SELECT e.id, e.program_id, e.chain_id FROM team_escalations e JOIN team_chains c ON c.id=e.chain_id AND "
                            "c.state='open' WHERE e.state='answered' AND e.program_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM team_runs r "
                            "WHERE r.id=e.answer_run AND r.outcome IS NULL) ORDER BY e.sent_no")
        rows = self.db.q("SELECT m.to_id, m.chain_id, m.level FROM team_messages m JOIN team_chains c ON c.id=m.chain_id AND c.state='open' "
                         "WHERE m.state='waiting' AND m.kind IN ('question','task','reply','outcome') AND m.level IN ('read','full') "
                         "AND m.to_id IS NOT NULL GROUP BY m.to_id, m.chain_id, m.level ORDER BY MIN(m.sent_no)")
        limits, usage, not_now = teams.limits(self.db), None, set()
        for answer, candidate in [*((row["id"], (row["program_id"], row["chain_id"], None)) for row in answers),
                                  *((None, (row["to_id"], row["chain_id"], row["level"])) for row in rows)]:
            await asyncio.sleep(0)              # with many that may not start, STOP must not have to wait for all of them
            program_id = candidate[0]
            if program_id in not_now or self._not_now(program_id):
                continue
            usage = usage or self._usage()
            if self._over_budget(limits, usage, candidate[1], share=answer is None):
                continue
            # The only waits. Everything is checked again after them, in one step with the start. Without its
            # desktop every tool call of the program fails, and the VM is asked only once about it.
            if not await self.ctx.programs.access_is_known(program_id, running=True):
                not_now.add(program_id)
            elif self._start_answer(answer) if answer is not None else self._start(
                    candidate, await self._known(program_id, self._waiting_for(*candidate))):
                usage = None

    def _not_now(self, program_id: int) -> str:
        """Why no run may start for a message to this program now."""
        if not self.in_order:
            return "not in order"
        runtime = self.ctx.runtime
        row = self.db.one("SELECT p.slug, t.hold FROM programs p LEFT JOIN team_programs t ON t.program_id=p.id WHERE p.id=?", (program_id,))
        if row is None or program_id in self._leaving:
            return "no such program"
        if row["hold"]:
            return "on hold"
        if program_id in self._desktop_off:
            return "its desktop is stopped"
        return runtime.routine_blocked(program_id) or ("" if runtime.is_free(program_id) else "busy")

    def _usage(self, running: bool = True) -> dict:
        """What the wake runs have used: of the grid and of each program that started their chains. A run that
        was called off before it began costs nothing. ``running``: also count those that are going on."""
        hour, day = _ago(3600), _ago(86400)
        out: dict = {"grid": dict.fromkeys(GRID_LIMITS, 0), "by": {}, "active": 0}
        for row in self.db.q("SELECT program_id, charged_to, model_calls, outcome, created_at, ended_at FROM team_runs WHERE kind='wake' "
                             "AND (outcome IS NULL OR (outcome != 'cancelled' AND (created_at > ? OR ended_at > ?)))", (day, day)):
            # A run that the user's answer has started is charged to nobody: it counts for the grid only.
            by = out["by"].setdefault(row["charged_to"], dict.fromkeys(GRID_LIMITS, 0)) if row["charged_to"] is not None else None
            recent = str(row["created_at"] or "9")
            for used in (out["grid"], by) if by is not None else (out["grid"],):
                used["runs_per_hour"] += recent > hour
                used["runs_per_day"] += recent > day
                used["model_calls_per_day"] += row["model_calls"] or 0
            # One that waits for the user does not keep the others from working.
            if running and row["outcome"] is None and row["program_id"] is not None and self.ctx.runtime.status(
                    row["program_id"])["status"] not in ("waiting_user", "waiting_approval", "paused"):
                out["active"] += 1
        return out

    def _over_budget(self, limits: dict[str, int], usage: dict, chain_id: int, share: bool = True) -> str:
        """``share``: also the part of the program that started the chain. Not for the user's answer."""
        if usage["active"] >= limits["parallel_runs"]:
            return "parallel_runs"
        starter = (self.db.one("SELECT program_id FROM team_chains WHERE id=?", (chain_id,)) or {}).get("program_id")
        for name in GRID_LIMITS:
            if usage["grid"][name] >= limits[name]:
                return name
            # Whoever sends nonsense can then not use up the day for everybody.
            if share and usage["by"].get(starter, {}).get(name, 0) >= max(1, limits[name] * limits["share_percent"] // 100):
                return "share_percent"
        return ""

    def activity(self) -> dict:
        """For the page: what was used, and which limits of the grid stop new runs at the moment."""
        limits, used = teams.limits(self.db), self._usage(running=False)["grid"]
        return {"runs_last_hour": used["runs_per_hour"], "runs_last_day": used["runs_per_day"],
                "model_calls_last_day": used["model_calls_per_day"], "reached": [n for n in GRID_LIMITS if used[n] >= limits[n]]}

    def _behind(self, message: dict) -> set[int]:
        """Everybody whose text may be in it."""
        return {message["from_id"], *self._via(message)} - {None}

    def _waiting_for(self, program_id: int, chain_id: int | None = None, level: str | None = None) -> set[int]:
        """Whose text waits for this program."""
        return {p for m in self.db.q("SELECT from_id, via FROM team_messages WHERE to_id=? AND state='waiting' AND (? IS NULL OR "
                                     "(chain_id=? AND level=?))", (program_id, chain_id, chain_id, level)) for p in self._behind(m)}

    def _behind_number(self, program_id: int, number: Any) -> set[int]:
        if type(number) is not int or abs(number) >= 2**63:
            return set()
        row = self.db.one("SELECT from_id, via FROM team_messages WHERE id=? AND to_id=?", (number, program_id))
        return self._behind(row) if row is not None else set()

    async def _known(self, program_id: int, others: set[int]) -> set[int]:
        """Of which of these programs it is certain what they can get at. The policy compares what the
        database says, and a command that changes it can have gone wrong halfway."""
        return {one for one in sorted({program_id, *others} if others else ()) if await self.ctx.programs.access_is_known(one)}

    def _certain(self, known: set[int], program_id: int, message: dict) -> bool:
        """Is it still so for this message? ``known`` was asked a moment ago: a message that has come since is
        not covered, and a change can have begun."""
        return all(one in known and self.ctx.programs.access_is_certain(one) for one in {program_id, *self._behind(message)})

    def _start(self, candidate: tuple, known: set[int]) -> bool:
        """Check everything and start the run, without waiting for anything in between."""
        program_id, chain_id, level = candidate
        db, queued = self.db, None
        try:
            with self.change() as after:
                if self._not_now(program_id) or self._over_budget(teams.limits(db), self._usage(), chain_id):
                    raise _Undo
                rules = Policy(teams.load(db))
                chain = db.one("SELECT * FROM team_chains WHERE id=? AND state='open'", (chain_id,))
                if chain is None or not rules.org.enabled or rules.org.problems:
                    raise _Undo
                named = []
                for message in db.q("SELECT * FROM team_messages WHERE to_id=? AND chain_id=? AND level=? AND state='waiting' "
                                    "AND kind IN ('question','task','reply','outcome') ORDER BY sent_no", candidate):
                    answer = None if message["kind"] == OUTCOME else self._decide(rules, message, self._via(message))
                    if answer is None or (answer.ok and self._certain(known, program_id, message)):
                        named.append(message)
                    elif answer.lasting:
                        self._end(after, message["id"], "cancelled" if message["kind"] in REQUESTS else "blocked", "policy")
                if not named:
                    return False
                # What it is reminded of. Not of a task in a run that can only look things up: it cannot finish one.
                still_open = [m for m in db.q(f"SELECT {_LIGHT} FROM team_messages WHERE to_id=? AND chain_id=? AND kind IN {_REQ} "
                                              "AND state='opened' AND (kind != 'task' OR ?) ORDER BY sent_no",
                                              (program_id, chain_id, int(level == FULL)))]
                requests = {m["reply_to"]: db.one("SELECT id, to_name FROM team_messages WHERE id=?", (m["reply_to"],)) or {}
                            for m in named if m["reply_to"]}
                program = rules.org.programs[program_id]
                started_by = "outcome" if all(m["kind"] == OUTCOME for m in named) else "message"
                run_id = db.x(
                    "INSERT INTO team_runs(kind, started_by, chain_id, program_id, program_name, level, hop, charged_to, named, created_at) "
                    "VALUES('wake',?,?,?,?,?,?,?,?,?)",
                    (started_by, chain_id, program_id, program.name, level, max(m["hop"] or 0 for m in named), chain["program_id"],
                     serialize.dumps([m["id"] for m in named]), serialize.now_iso()))
                closed = {message_id: item["id"] for message_id, item in self._told(
                    m["id"] for m in named if m["kind"] == OUTCOME and not m["reply_to"]).items()}
                text = team_tools.notice(named, still_open, rules.org, team_tools.relations(rules.org, program_id), level, closed)
                if not self.ctx.runtime.start_team_run(program_id, run_id, text, team_tools.chat_notice(named, requests, closed)):
                    raise _Undo
                queued = run_id
                after.chains[chain_id] = None
                after.programs[program_id] = None
            return True
        except _Undo:
            return False
        except BaseException:
            if queued is not None:                      # its row is undone, and the next one gets its number
                self.ctx.runtime.take_back(program_id, queued)
            raise

    def _start_answer(self, escalation_id: int) -> bool:
        """The same for the user's answer to an item. The run that brings it belongs to the chain of the item,
        and has the tools of the run that put it on the list: all of them only if that run had them, or the
        user has allowed the program to act on the answer. The item says ``delivered`` when the run takes the
        answer into its conversation (``answer_taken``), not before."""
        db, queued, program_id = self.db, None, None
        try:
            with self.change() as after:
                item = db.one("SELECT * FROM team_escalations WHERE id=? AND state='answered' AND program_id IS NOT NULL", (escalation_id,))
                if item is None or db.one("SELECT 1 AS n FROM team_runs WHERE id=? AND outcome IS NULL", (item["answer_run"],)):
                    raise _Undo
                program_id, chain_id = item["program_id"], item["chain_id"]
                if self._not_now(program_id) or self._over_budget(teams.limits(db), self._usage(), chain_id, share=False):
                    raise _Undo
                org = teams.load(db)
                chain = db.one("SELECT 1 AS n FROM team_chains WHERE id=? AND state='open'", (chain_id,))
                if chain is None or not org.enabled or org.problems or program_id not in org.programs:
                    raise _Undo
                level = FULL if item["level"] == FULL or item["allow_work"] == 1 else READ
                run_id = db.x(
                    "INSERT INTO team_runs(kind, started_by, chain_id, program_id, program_name, level, hop, charged_to, named, created_at) "
                    "VALUES('wake','answer',?,?,?,?,?,NULL,'[]',?)",
                    (chain_id, program_id, org.programs[program_id].name, level, item["hop"] or 0, serialize.now_iso()))
                db.x("UPDATE team_escalations SET answer_run=? WHERE id=?", (run_id, item["id"]))
                if not self.ctx.runtime.start_team_run(
                        program_id, run_id, team_tools.answer_text(item["id"], item["answer"] or "", level != FULL),
                        item["answer"] or "", answer=item["id"]):
                    raise _Undo
                queued = run_id
                after.chains[chain_id] = None
                after.programs[program_id] = None
            return True
        except _Undo:
            return False
        except BaseException:
            if queued is not None:
                self.ctx.runtime.take_back(program_id, queued)
            raise

    # =============================================================================================
    # the user stops, holds and releases
    # =============================================================================================
    def _hold(self, after: _After, program_id: int, reason: str) -> None:
        self.db.x("UPDATE team_programs SET hold=? WHERE program_id=?", (reason, program_id))
        after.programs[program_id] = None

    def _concerned(self, program_id: int) -> bool:
        """Could another program start this one again? Then a STOP has to hold its messages."""
        if self.db.one("SELECT 1 AS n FROM team_messages WHERE to_id=? AND state IN ('waiting','opened') LIMIT 1", (program_id,)):
            return True
        if self.db.one(f"SELECT 1 AS n FROM team_escalations WHERE program_id=? AND state IN {_LIVE} LIMIT 1", (program_id,)):
            return True                                 # the user's answer would start it
        return teams.enabled(self.db) and any(program_id in pair for pair in Policy(teams.load(self.db)).linked_pairs())

    def user_stop(self, program_id: int, team_run: int | None) -> None:
        """STOP. Called before anything is awaited: the end of the run delivers the next message, and that
        would start the program again while the user is stopping it. ``team_run``: the row of the run that
        is going on, or waits in the queue."""
        if self._desktop_off.get(program_id):
            self._desktop_off[program_id] = False       # not the work is stopped but the desktop: it goes on later
            return
        with self.change() as after:
            row = self._ending(after, program_id, team_run)
            if row is not None and row["chain_id"] is not None:
                self._take_out(after, program_id, row["chain_id"], "stopped")
            if self._concerned(program_id):
                self._hold(after, program_id, "stopped")

    def _ending(self, after: _After, program_id: int, team_run: int | None) -> dict | None:
        """The user ends this run. Its row ends at once: however the run comes to its end, nothing that it was
        working on waits for the program again."""
        after.ending.add(team_run)
        row = self._active(program_id, team_run)
        if row is not None:
            self._end_run(after, row, "stopped" if row["started_at"] else "cancelled")
        return row

    def user_reset(self, program_id: int, team_run: int | None, reason: str = "reset") -> None:
        """RESET, and the start of a delete: the program forgets what it was working on, so nothing half done
        goes on, in any chain. What it has not opened yet waits until the user releases it."""
        with self.change() as after:
            row = self._ending(after, program_id, team_run)
            chains = {r["chain_id"] for r in self.db.q(
                "SELECT m.chain_id FROM team_messages m JOIN team_chains c ON c.id=m.chain_id AND c.state='open' WHERE "
                f"(m.to_id=? AND m.kind IN {_REQ} AND m.state IN ('waiting','opened') AND m.opened_at IS NOT NULL) "
                f"OR (m.from_id=? AND m.kind IN {_REQ} AND m.state IN ('waiting','opened')) "
                "OR (m.to_id=? AND m.kind IN ('reply','outcome') AND m.state='waiting') "
                "UNION SELECT id FROM team_chains WHERE state='open' AND program_id=? "
                # ... and where it has put something on the user's list, also if that is answered: an answer that it
                # has not got would be a "yes" to a question that it no longer knows.
                f"UNION SELECT e.chain_id FROM team_escalations e WHERE e.program_id=? AND e.state IN {_LIVE}", (program_id,) * 5)}
            for chain_id in chains | ({row["chain_id"]} if row is not None else set()) - {None}:
                self._take_out(after, program_id, chain_id, reason)
            if self._concerned(program_id):
                self._hold(after, program_id, "stopped")

    def kill(self) -> None:
        """Part of the transaction that stores the kill switch: every open chain is closed for good, and nothing
        waits any more, also no note whose chain was done when it was sent. Again when it is switched off, in
        case it did not work the first time."""
        with self.change() as after:
            for row in self.db.q("SELECT id FROM team_chains WHERE state='open'"):
                self._close_chain(after, row["id"], "kill")
            for row in self.db.q("SELECT id, kind FROM team_messages WHERE state='waiting'"):
                self._end(after, row["id"], "stopped" if row["kind"] in REQUESTS else "blocked", "kill", quiet=True)

    def desktop_stopping(self, program_id: int) -> None:
        self._desktop_off[program_id] = True

    def desktop_back(self, program_id: int) -> None:
        """Started again, or it could not be stopped."""
        self._desktop_off.pop(program_id, None)
        self.poke()

    def leaving(self, program_id: int) -> None:
        """A delete begins: nothing is delivered to it any more, although its row still exists."""
        self._leaving.add(program_id)
        self.user_reset(program_id, self.ctx.runtime.team_run_of(program_id), "deleted")

    def stays(self, program_id: int) -> None:
        """The delete has ended. If it failed, the program is held like after a RESET: its conversation is gone."""
        self._leaving.discard(program_id)
        if self.db.one("SELECT 1 AS n FROM programs WHERE id=?", (program_id,)) is None:
            self._desktop_off.pop(program_id, None)     # the next program can get its id
            self._refused = {key: seen for key, seen in self._refused.items() if key[0] != program_id}
        self.poke()

    def release(self, program_id: int | None = None) -> dict:
        """POST /api/teams/release: one program, or all."""
        if program_id is not None and self.db.one("SELECT 1 AS n FROM programs WHERE id=?", (program_id,)) is None:
            raise ApiError(404, "No such program")
        with self.change() as after:
            rows = self.db.q("SELECT t.program_id, t.hold, p.slug FROM team_programs t JOIN programs p ON p.id=t.program_id "
                             "WHERE t.hold IS NOT NULL AND (? IS NULL OR t.program_id=?)", (program_id, program_id))
            for row in rows:
                self.db.x("UPDATE team_programs SET hold=NULL WHERE program_id=?", (row["program_id"],))
                after.programs[row["program_id"]] = None
                after.audit.append(("user", "team.release", {"slug": row["slug"], "was": row["hold"]}))
            after.poke = True
        return {"released": [row["program_id"] for row in rows]}

    def stop_chain(self, chain_id: int) -> dict:
        """POST /api/teams/chains/{id}/stop."""
        with self.change() as after:
            row = self.db.one("SELECT state, reason FROM team_chains WHERE id=?", (chain_id,))
            if row is None:
                raise ApiError(404, "No such chain")
            # A run that the user has joined goes on after its chain was closed for another reason, until now.
            running = row["reason"] not in ("user", "kill") and self.db.one(
                "SELECT 1 AS n FROM team_runs WHERE chain_id=? AND kind='wake' AND outcome IS NULL LIMIT 1", (chain_id,))
            if (row["state"] == OPEN or running
                    or self.db.one("SELECT 1 AS n FROM team_messages WHERE chain_id=? AND state='waiting' LIMIT 1", (chain_id,))):
                self._close_chain(after, chain_id, "user")
                self.db.x("UPDATE team_chains SET reason='user' WHERE id=?", (chain_id,))
                after.audit.append(("user", "team.chain_stop", {"chain_id": chain_id}))
        return self.chain(chain_id)

    # =============================================================================================
    # start, end, and every 30 seconds
    # =============================================================================================
    def prepare(self) -> dict[int, bool]:
        """Before the runtime starts: everything that was going on when the server ended. Returns whose pause
        has changed. If it fails, ``tick`` tries it again. Until then no run has a row in ``team_runs``, so none
        can be taken for one of before."""
        db = self.db
        db.x("UPDATE team_runs SET run_id=NULL WHERE run_id IS NOT NULL AND run_id NOT IN (SELECT id FROM runs)")
        org = teams.load(db)
        with db.tx():
            again = teams.sync_pauses(db, org)
        for program_id, paused in again.items():
            self.ctx.audit.log("system", "team.pause" if paused else "team.resume", {
                "slug": org.programs[program_id].slug, "reason": "the unit is still paused" if paused else "no paused unit covers it"})
        with db.tx():
            with self.change() as after:
                for run in db.q("SELECT * FROM team_runs WHERE outcome IS NULL ORDER BY id"):
                    self._end_run(after, run, "interrupted")
                if self._kill_owed or db.get_setting("kill") == "1":
                    self.kill()
                after.programs.clear()      # nobody is listening yet
            # Nothing another program asked for starts by itself after a restart. After the change, because
            # that is when it turns out what has ended while the server was off, and who hears of it.
            for row in db.q("SELECT DISTINCT m.to_id FROM team_messages m JOIN team_chains c ON c.id=m.chain_id AND c.state='open' "
                            f"WHERE m.to_id IS NOT NULL AND ((m.kind IN {_REQ} AND m.state IN ('waiting','opened')) "
                            "OR (m.kind IN ('reply','outcome') AND m.state='waiting'))"):
                db.x("UPDATE team_programs SET hold=COALESCE(hold, 'restart') WHERE program_id=?", (row["to_id"],))
            # Nor does an answer of the user that its program has not got: it was given before the restart.
            for row in db.q("SELECT DISTINCT e.program_id FROM team_escalations e JOIN team_chains c ON c.id=e.chain_id AND c.state='open' "
                            "WHERE e.program_id IS NOT NULL AND e.state='answered'"):
                db.x("UPDATE team_programs SET hold=COALESCE(hold, 'restart') WHERE program_id=?", (row["program_id"],))
        self.put_away_results()
        self.in_order, self._kill_owed = True, False
        return again

    def put_away_results(self, program_id: int | None = None, run_id: int | None = None) -> None:
        """Replace results of ``team_inbox`` in the stored transcript by a reference to them. Another
        program's text is not sent to the model again in later runs, nor by an older version."""
        sql, params = "SELECT id, msg FROM history WHERE msg LIKE '%\"_team\"%'", ()
        if program_id is not None:
            sql, params = sql + " AND program_id=? AND run_id IS ?", (program_id, run_id)
        with self.db.tx():
            for row in self.db.q(sql, params):
                message = serialize.loads(row["msg"], {})
                if isinstance(message.get("_team"), dict):
                    message["content"] = self.reference(message.pop("_team"))
                    self.db.x("UPDATE history SET msg=? WHERE id=?", (serialize.dumps(message), row["id"]))

    def start(self) -> None:
        self._ready = self.in_order
        self._ticker = asyncio.get_running_loop().create_task(self._tick())
        self.poke()

    def _catch_up(self) -> None:
        """``prepare`` has failed, or ``released``. Once more, now that the server is running."""
        flags = self.prepare()
        self.ctx.runtime.pauses_changed(flags)
        for row in self.db.q("SELECT id FROM programs"):
            self._step(self.ctx.programs.publish, row["id"])        # paused or on hold since
        self._ready = self._ticker is not None
        log.info("messages between programs are in order again")

    def released(self) -> None:
        """The kill switch is about to be switched off. Nothing can have been sent meanwhile. But if closing the
        chains has failed when it was switched on, what programs have sent each other before would go on now.
        If it fails again, the programs work and their messages do not, until ``tick`` has put them in order."""
        try:
            self.kill()
        except Exception:
            log.exception("team messages: closing them before the kill switch is switched off failed; nothing is sent or delivered")
            self._kill_owed, self.in_order, self._ready = True, False, False
            teams.refresh(self.ctx)

    async def close(self) -> None:
        self._ready = False
        for task in (self._ticker, self._pumping):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                self.tick()
            except Exception:
                log.exception("looking after the messages failed")

    def tick(self) -> None:
        if maintenance(self.ctx):
            return
        now = time.monotonic()
        passed, self._ticked = min(now - self._ticked, 2 * TICK_SECONDS), now
        self._refused = {k: v for k, v in self._refused.items() if now - v[0] < 2 * REFUSAL_SECONDS}
        if not self.in_order:
            self._catch_up()
        if (self.db.one("SELECT 1 AS n FROM team_messages LIMIT 1") is None
                and self.db.one("SELECT 1 AS n FROM team_escalations LIMIT 1") is None):
            return
        with self.change() as after:        # settle: some things end because of the time
            for row in self.db.q("SELECT * FROM team_runs WHERE outcome IS NULL AND program_id IS NOT NULL ORDER BY id"):
                if not self.ctx.runtime.has_team_run(row["program_id"], row["id"]):
                    log.error("run %s of program %s has ended without a word", row["id"], row["program_id"])
                    self._end_run(after, row, "error")          # it would take up a place for ever
                elif self._too_long(row, passed):
                    self.ctx.runtime.wake_run(row["program_id"]).timed_out = True
                    after.stop.setdefault(row["id"], "time")
        self.prune()
        teams.refresh(self.ctx)             # a limit of the grid may be free again
        self.poke()

    def _too_long(self, row: dict, passed: float) -> bool:
        """Has this wake run worked for longer than it may? Three that never end would keep everybody else's
        messages waiting. Time in which it waits for the user does not count, and what the user has
        joined is the user's."""
        run = self.ctx.runtime.wake_run(row["program_id"])
        if run is None or run.id != row["id"] or row["user_wrote"]:
            return False
        if self.ctx.runtime.status(run.program_id)["status"] == "working":
            run.worked += passed
        return run.worked >= 60 * teams.limits(self.db)["work_minutes_per_run"]

    def prune(self) -> None:
        """Keep the newest messages. Never one that something still depends on, nor one that an hourly or
        daily limit still counts."""
        db = self.db
        ended = ("m.state NOT IN ('waiting') AND NOT (m.state='opened' AND m.kind IN ('question','task')) "
                 "AND NOT EXISTS (SELECT 1 FROM team_chains c WHERE c.id=m.chain_id AND c.state='open') "
                 "AND NOT EXISTS (SELECT 1 FROM team_opened o JOIN team_runs r ON r.id=o.team_run_id WHERE o.message_id=m.id AND r.outcome IS NULL) "
                 "AND m.created_at < ?")
        size = db.one("SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(CAST(body AS BLOB))), 0) AS bytes FROM team_messages")
        over, bytes_over = size["n"] - KEEP_MESSAGES, size["bytes"] - KEEP_BYTES
        if over > 0 or bytes_over > 0:
            gone = []
            for row in db.q(f"SELECT m.id, LENGTH(CAST(m.body AS BLOB)) AS bytes FROM team_messages m WHERE {ended} ORDER BY m.id", (_ago(2 * 3600),)):
                if over <= 0 and bytes_over <= 0:
                    break
                gone.append((row["id"],))
                over, bytes_over = over - 1, bytes_over - (row["bytes"] or 0)
            with db.tx():
                for params in gone:
                    db.x("DELETE FROM team_opened WHERE message_id=?", params)
                    db.x("DELETE FROM team_messages WHERE id=?", params)
        with db.tx():
            # Items of the user's list that have ended, beyond the newest. Never one that the hourly limit still
            # counts, that its program has still to hear of, or whose answer a run is about to take.
            db.x("DELETE FROM team_escalations WHERE state IN ('delivered','closed') AND created_at < ? AND id <= COALESCE(("
                 "SELECT id FROM team_escalations WHERE state IN ('delivered','closed') ORDER BY id DESC LIMIT 1 OFFSET ?), 0) "
                 "AND NOT EXISTS (SELECT 1 FROM team_chains c WHERE c.id=team_escalations.chain_id AND c.state='open') "
                 "AND NOT EXISTS (SELECT 1 FROM team_messages m WHERE m.id=team_escalations.told_by AND m.state='waiting') "
                 "AND NOT EXISTS (SELECT 1 FROM team_runs r WHERE r.id=team_escalations.answer_run AND r.outcome IS NULL)",
                 (_ago(2 * 3600), KEEP_ESCALATIONS))
            db.x("DELETE FROM team_runs WHERE outcome IS NOT NULL AND COALESCE(ended_at, created_at) < ? AND created_at < ? "
                 "AND (chain_id IS NULL OR (NOT EXISTS (SELECT 1 FROM team_messages m WHERE m.chain_id=team_runs.chain_id) "
                 "AND NOT EXISTS (SELECT 1 FROM team_escalations e WHERE e.chain_id=team_runs.chain_id)))",
                 (_ago(48 * 3600), _ago(48 * 3600)))
            db.x("DELETE FROM team_opened WHERE NOT EXISTS (SELECT 1 FROM team_runs r WHERE r.id=team_opened.team_run_id)")
            db.x("DELETE FROM team_chains WHERE state!='open' AND NOT EXISTS (SELECT 1 FROM team_messages m WHERE m.chain_id=team_chains.id) "
                 "AND NOT EXISTS (SELECT 1 FROM team_escalations e WHERE e.chain_id=team_chains.id) "
                 "AND NOT EXISTS (SELECT 1 FROM team_runs r WHERE r.chain_id=team_chains.id)")

    # =============================================================================================
    # for the pages
    # =============================================================================================
    def program_info(self, program_id: int) -> dict:
        """What a Program object says about messages."""
        running = getattr(self.ctx.runtime, "wake_run", None)
        run = running(program_id) if running is not None else None
        row = self.db.one("SELECT hold, own_paused FROM team_programs WHERE program_id=?", (program_id,)) or {}
        out = {"paused_by": teams.covering(self.db, program_id), "own_paused": None if row.get("own_paused") is None else bool(row["own_paused"]),
               "team_hold": row.get("hold"), "team_run": None}
        if run is not None:
            wake = self.db.one("SELECT chain_id FROM team_runs WHERE id=?", (run.id,)) or {}
            out["team_run"] = {"started_by": run.started_by, "level": self.level(run.id), "chain_id": wake.get("chain_id"),
                               "from": [{"name": m["name"], "kind": m["kind"]} for m in (self.origin(run) or {}).get("messages", [])]}
        return out

    @staticmethod
    def _shown(row: dict, org: Org) -> dict:
        def end(side: str) -> dict:
            return {"id": row[side + "_id"], "slug": row[side + "_slug"], "name": row[side + "_name"], "model": row[side + "_model"] or None}
        via = [p for p in TeamMessages._via(row) if p != row["from_id"]]
        return {"id": row["id"], "chain_id": row["chain_id"], "hop": row["hop"], "level": row["level"], "kind": row["kind"],
                "from": end("from") if row["kind"] != OUTCOME else None, "to": end("to"), "reply_to": row["reply_to"],
                "subject": row["subject"] or "", "text": row["body"] or "",
                "may_carry_text_of": [{"id": p, "name": org.programs[p].name} for p in via if p in org.programs],
                "state": row["state"], "reason": row["reason"], "attempts": row["attempts"],
                "created_at": row["created_at"], "opened_at": row["opened_at"], "ended_at": row["ended_at"]}

    def log(self, *, before: int | None = None, limit: int = 50, unit: int | None = None, program: str = "", kind: str = "",
            state: str = "", chain: int | None = None) -> dict:
        """GET /api/teams/messages, newest first."""
        org = teams.load(self.db)
        where, params = ["1=1"], []
        for column, value in (("id <", before), ("chain_id =", chain)):
            if value is not None:
                where.append(f"{column} ?")
                params.append(value)
        for column, value in (("kind", kind), ("state", state)):
            if value:
                where.append(f"{column} = ?")
                params.append(value)
        if program:
            # By name as it was then, so that the messages of a deleted program can be found too.
            where.append("(from_name = ? COLLATE NOCASE OR to_name = ? COLLATE NOCASE OR from_slug = ? OR to_slug = ?)")
            params += [program] * 4
        if unit is not None:
            if unit not in org.units:
                raise ApiError(404, "No such unit")
            people = sorted({*org.units[unit].members, org.units[unit].manager_id} - {None})
            marks = ",".join("?" * len(people)) or "NULL"
            where.append(f"(from_id IN ({marks}) OR to_id IN ({marks}))")
            params += people * 2
        rows = self.db.q("SELECT * FROM team_messages WHERE %s ORDER BY id DESC LIMIT ?" % " AND ".join(where), (*params, limit + 1))
        return {"messages": [self._shown(r, org) for r in rows[:limit]], "has_more": len(rows) > limit}

    def chain(self, chain_id: int) -> dict:
        """GET /api/teams/chains/{id}: everything in it, in order."""
        row = self.db.one("SELECT * FROM team_chains WHERE id=?", (chain_id,))
        if row is None:
            raise ApiError(404, "No such chain")
        org = teams.load(self.db)
        runs = []
        for run in self.db.q("SELECT id, run_id, kind, started_by, program_id, program_name, level, hop, model_calls, outcome, created_at, "
                             "started_at, ended_at FROM team_runs WHERE chain_id=? ORDER BY id", (chain_id,)):
            opened = self.db.q("SELECT message_id FROM team_opened WHERE team_run_id=? ORDER BY message_id", (run["id"],))
            runs.append({**run, "opened_message_ids": [o["message_id"] for o in opened]})
        return {**row, "messages": [self._shown(m, org) for m in self.db.q("SELECT * FROM team_messages WHERE chain_id=? ORDER BY id", (chain_id,))],
                "runs": runs, "escalations": [self._shown_item(item, org) for item in self.db.q(
                    "SELECT * FROM team_escalations WHERE chain_id=? ORDER BY id", (chain_id,))]}


def secrets_file(slug: str, path: Any) -> bool:
    """Does this path, as a tool got it, mean the file with the program's own secrets?"""
    if not isinstance(path, str):
        return False
    return os.path.normpath("/" + os.path.expanduser(path.strip())).endswith(
        (f"/cybertron/programs/{slug}.env", f"/cybertron-env/{slug}.env"))
