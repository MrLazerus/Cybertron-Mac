"""The size limit for the stored details of tool steps (SPEC 4.6, "Storage"). Off until the user switches it on.

With it on, each program's tool cards are kept below a size: after a tool step that takes them over it, the oldest
ones are shortened, a few at each step, until they are below 90 % of it. The sizes are added up in memory. Before
anything is shortened they are added up again from the database, in a worker thread, so that a number that has
become wrong never costs the user anything.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from . import secret_guard, storage_data as data

log = logging.getLogger("cybertron.storage")

SIZES_MB = (50, 100, 250, 500)
DEFAULT_MB = 100
NEWEST_CARDS = 50                   # never shortened
TARGET = 0.9
STEP_CARDS, STEP_SECONDS = 20, 0.02     # at most this much after one tool step
REST_STEPS = 20                     # when nothing was left to shorten: tool steps until the next look


@dataclass
class _Total:
    bytes: int | None = None        # None: not added up yet
    fresh: bool = False             # just added up from the database
    catching_up: bool = False       # over the limit, and not below 90 % of it again
    added: int = 0                  # written while the sum is made
    upto: int = 0                   # what has a lower number is shortened already, or stays
    rest: int = 0


class ToolLimit:
    def __init__(self, storage: Any):
        self.storage = storage
        self.db = storage.db
        self.on = self.db.get_setting("storage_tool_limit", "0") == "1"
        try:
            self.megabytes = int(self.db.get_setting("storage_tool_limit_mb") or DEFAULT_MB)
        except ValueError:
            self.megabytes = DEFAULT_MB
        self.unit = 1_000_000       # smaller in tests
        self._totals: dict[int, _Total] = {}
        self._sums: set[asyncio.Task] = set()

    @property
    def bytes(self) -> int:
        return self.megabytes * self.unit

    def store(self, on: bool, megabytes: int | None = None) -> None:
        with self.db.tx():
            self.db.set_setting("storage_tool_limit", "1" if on else "0")
            if megabytes is not None:
                self.db.set_setting("storage_tool_limit_mb", str(megabytes))
        self.on, self.megabytes = on, megabytes or self.megabytes
        self._totals.clear()

    def forget(self, program_id: int) -> None:
        """Its cards were shortened or deleted. A sum that is being made for the old ones is thrown away."""
        self._totals.pop(program_id, None)

    def plan(self, reader: data.Reader, program_id: int, megabytes: int) -> data.Part | None:
        limit = megabytes * self.unit
        return data.plan_by_size(reader, program_id, limit, int(limit * TARGET), NEWEST_CARDS)

    # -- after a tool step -----------------------------------------------------------------------
    def step_done(self, program_id: int, run_id: int, message_id: int) -> None:
        """Called by the runtime when the result is stored for the model. Never raises: the step is done."""
        if not self.on:
            return
        try:
            self._step_done(program_id, run_id, message_id)
        except Exception:
            log.exception("keeping the tool details of program %s below the limit failed", program_id)

    def _step_done(self, program_id: int, run_id: int, message_id: int) -> None:
        row = self.db.one("SELECT LENGTH(CAST(tool AS BLOB)) AS n FROM messages WHERE id=?", (message_id,))
        size = int((row or {}).get("n") or 0)
        total = self._totals.get(program_id)
        if total is None:
            total = self._totals[program_id] = _Total()
            self._add_up(program_id, total)     # what was just written is in it
            return
        if total.bytes is None:
            total.added += size
            return
        total.bytes += size
        if total.bytes <= self.bytes * (TARGET if total.catching_up else 1):
            total.fresh = total.catching_up = False
            return
        if total.rest:
            total.rest -= 1
            return
        if self.storage.maintenance() or self.storage._upgrade() or self.storage.job is not None or self.storage.cannot_shorten():
            return
        if not total.fresh:
            total.bytes, total.added = None, 0
            self._add_up(program_id, total)
            return
        total.catching_up = True
        self._shorten(program_id, run_id, total)

    def _add_up(self, program_id: int, total: _Total) -> None:
        # Read here, before anything can be written in between: later cards are added as they come.
        newest = self.db.one("SELECT MAX(id) AS n FROM messages WHERE program_id=?", (program_id,))["n"] or 0

        async def add_up() -> None:
            try:
                found = await self.storage.read(lambda reader: data.card_total(reader.q, program_id, newest))
            except Exception as exc:
                if not isinstance(exc, data.Stopped):
                    log.warning("adding up the tool details of program %s failed", program_id, exc_info=True)
                if self._totals.get(program_id) is total:
                    del self._totals[program_id]        # the next tool step tries again
                return
            if self._totals.get(program_id) is total:   # otherwise a reset or a clean-up has overtaken it
                total.bytes, total.fresh, total.added = found + total.added, True, 0

        task = asyncio.get_running_loop().create_task(add_up())
        self._sums.add(task)
        task.add_done_callback(self._sums.discard)

    def _shorten(self, program_id: int, run_id: int, total: _Total) -> None:
        db, until = self.db, time.monotonic() + STEP_SECONDS
        end = data.newest_cards_from(db.q, program_id, NEWEST_CARDS) - 1
        running = db.one("SELECT MIN(id) AS n FROM messages WHERE program_id=? AND run_id=?", (program_id, run_id))["n"]
        if running is not None:
            end = min(end, running - 1)
        assert total.bytes is not None
        done = 0
        with db.tx():
            last = data.window(db.q, program_id, total.upto, end)
            if last is None:
                total.rest = REST_STEPS
                return
            keep = data.protected(db.q, program_id)
            for message_id, row_id, saved, old, new in data.candidates(
                    db.q, "details", program_id, total.upto, last, 0, keep, "limit",
                    secret_guard.card_cleaner(getattr(self.storage.ctx, "guard", None), program_id)):
                if done >= STEP_CARDS or time.monotonic() > until or total.bytes <= self.bytes * TARGET:
                    break
                if data.change(db, "details", row_id, old, new):
                    total.bytes -= saved
                    done += 1
                total.upto = message_id
            else:
                total.upto = last
