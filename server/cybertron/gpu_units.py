"""GPU hours of a unit: how much its manager may ask for in 7 days (SPEC section 14).

The owner sets them; without them a manager can ask for nothing in the name of a unit. They are an upper bound on what is
asked, never a permission: the owner says yes to every single job as everywhere else.

What counts is kept in ``gpu_unit_hours``, one row for each job that was approved for a unit: its estimate as long as it waits
or runs, and the time it has really run once it has ended. The rows belong to the unit's id, which is never given out again. So
a new name, another manager or a deleted program changes nothing about what was used, and a restart gives no new hours.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from cybertron_common import hostgpu

from . import serialize
from .gpu import GpuError

DAYS = 7
MAX_HOURS = 24 * DAYS
KEEP_DAYS = 30
GAP_SECONDS = 60.0              # two looks further apart than this say nothing about the time between them
WAITING, RUNNING, AWAY = "waiting", "running", "away"       # of a job that has not ended; "away": Use GPU is off


def _moment(text: object) -> datetime | None:
    try:
        found = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def _seconds(begin: object, end: object) -> float | None:
    """None: one of them is no time, or the clock was set back in between."""
    first, last = _moment(begin), _moment(end)
    return (last - first).total_seconds() if first and last and last >= first else None


def _days(days: float) -> str:
    return serialize.now_iso_ago(-days * 24 * 3600)


def _limit(tool: str) -> float:
    return hostgpu.LIMITS["train_hours" if tool == "gpu_lora_train" else "other_hours"] * 3600.0


def hours_text(hours: float) -> str:
    """Two digits, so that a job of a minute is not shown as nothing."""
    return "%g" % round(hours, 2)


def from_the_user(teams: Any, run: Any) -> bool:
    """May a manager ask in this run for a job for its unit, although the run has to do with a message of another program?
    Only when the user is at the beginning of it all: a routine at the start of the chain is none, and a run that may only
    look things up asks for nothing."""
    if teams is None or run is None or teams.read_only(run):
        return False
    if run.kind != "wake":
        return run.started_by == "user"
    row = teams.db.one("SELECT c.started_by FROM team_runs r JOIN team_chains c ON c.id=r.chain_id WHERE r.id=?", (run.id,))
    return row is not None and row["started_by"] == "user"


class Units:
    """``ctx.gpu.units``. All of it is synchronous, so nothing happens between looking at the hours and taking some."""

    def __init__(self, db: Any):
        self.db = db
        self._looked: dict[str, float] = {}         # approval -> time.monotonic() of the last look at its job
        # An older version may have deleted units without knowing of this.
        db.x("DELETE FROM gpu_unit_budgets WHERE unit_id NOT IN (SELECT id FROM team_units)")
        db.x("DELETE FROM gpu_unit_hours WHERE ended_at < ?", (_days(-KEEP_DAYS),))

    # -- what the owner sets ------------------------------------------------------------------------
    def listing(self) -> list[dict]:
        hours = {row["unit_id"]: row["hours_per_week"] for row in self.db.q("SELECT unit_id, hours_per_week FROM gpu_unit_budgets")}
        out = []
        for unit in self.db.q("SELECT id, name FROM team_units ORDER BY position, id"):
            used, planned = self.taken(unit["id"])
            out.append({"id": str(unit["id"]), "name": str(unit["name"] or ""), "hours": hours.get(unit["id"]),
                        "used_hours": round(used, 2), "queued_hours": round(planned, 2)})
        return out

    def set_hours(self, unit_id: int, hours: float | None) -> str:
        """Returns the name of the unit."""
        unit = self.db.one("SELECT id, name FROM team_units WHERE id=?", (unit_id,))
        if unit is None:
            raise GpuError("There is no such unit any more.", "not_available", 404)
        if hours:
            self.db.x("INSERT OR REPLACE INTO gpu_unit_budgets(unit_id, hours_per_week, updated_at) VALUES(?,?,?)",
                      (unit_id, hours, serialize.now_iso()))
        else:
            self.db.x("DELETE FROM gpu_unit_budgets WHERE unit_id=?", (unit_id,))
        return str(unit["name"] or "")

    # -- what a program may ask for -----------------------------------------------------------------
    def managed(self, program: dict) -> list[dict]:
        """For gpu_capabilities: the units it can name, with what is left."""
        own = {str(row["id"]) for row in self.db.q("SELECT id FROM team_units WHERE manager_id=?", (program["id"],))}
        return [{"unit": unit["id"], "name": unit["name"], "hours_in_7_days": unit["hours"] or 0, "used": unit["used_hours"],
                 "waiting_or_running": unit["queued_hours"]} for unit in self.listing() if unit["id"] in own]

    def manages(self, program: dict, text: str) -> dict:
        """The unit that this program manages. The same answer for one that does not exist and one of somebody else."""
        number = int(text) if text.isascii() and text.isdigit() and len(text) < 19 and text[0] != "0" else 0
        unit = self.db.one("SELECT id, name, parent_id, paused FROM team_units WHERE id=? AND manager_id=?", (number, program["id"]))
        if unit is None:
            raise GpuError("You do not manage a unit with this id. gpu_capabilities names yours. Without \"unit\" the job is your own.", "gpu_budget")
        above, seen = unit, set()
        while above is not None and above["id"] not in seen:
            if above["paused"]:
                raise GpuError("The unit %s is paused, so it gets no GPU jobs." % _quoted(above["name"]), "gpu_budget")
            seen.add(above["id"])
            above = self.db.one("SELECT id, name, parent_id, paused FROM team_units WHERE id=?", (above["parent_id"],))
        return unit

    def room(self, program: dict, text: str, minutes: float) -> dict:
        """{"id", "name", "hours", "taken", "needs"} when this job fits into the hours of the unit, or the reason why not."""
        unit = self.manages(program, text)
        name = _quoted(unit["name"])
        row = self.db.one("SELECT hours_per_week FROM gpu_unit_budgets WHERE unit_id=?", (unit["id"],))
        hours = row["hours_per_week"] if row else None
        if not isinstance(hours, (int, float)) or not hours > 0:
            raise GpuError("The unit %s has no GPU hours. Only the user can give it some, in Settings > Use GPU." % name, "gpu_budget")
        used, planned = self.taken(unit["id"])
        needs, taken = minutes / 60, used + planned
        if taken + needs > hours + 1e-6:
            raise GpuError("The unit %s has %s GPU hours in %d days. %s are used and %s are planned for jobs that wait or run, and this job needs "
                           "about %s. Ask for a shorter job, wait, or tell the user, who can change the hours in Settings." % (
                               name, hours_text(hours), DAYS, hours_text(used), hours_text(planned), hours_text(needs)), "gpu_budget")
        return {"id": unit["id"], "name": str(unit["name"] or ""), "hours": hours, "taken": taken, "needs": needs}

    def taken(self, unit_id: int) -> tuple[float, float]:
        """(hours used in the last 7 days, hours of jobs that wait or run)"""
        # What ended in the future was written before the clock was set back. It goes on counting, but not for years.
        if self.db.one("SELECT 1 AS n FROM gpu_unit_hours WHERE ended_at > ? LIMIT 1", (_days(DAYS),)):    # looking writes nothing else
            self.db.x("UPDATE gpu_unit_hours SET ended_at=? WHERE ended_at > ?", (serialize.now_iso(), _days(DAYS)))
        row = self.db.one("SELECT COALESCE(SUM(CASE WHEN ended_at IS NOT NULL THEN used END), 0) AS used, "
                          "COALESCE(SUM(CASE WHEN ended_at IS NULL THEN MAX(estimate, used + unsure) END), 0) AS planned "
                          "FROM gpu_unit_hours WHERE unit_id=? AND (ended_at IS NULL OR ended_at > ?)", (unit_id, _days(-DAYS)))
        return row["used"] / 3600, row["planned"] / 3600

    # -- jobs ---------------------------------------------------------------------------------------
    def reserve(self, approval: str, unit_id: int, tool: str, minutes: float) -> None:
        now = serialize.now_iso()
        self.db.x("INSERT INTO gpu_unit_hours(approval, unit_id, tool, state, estimate, used, unsure, looked_at, created_at) VALUES(?,?,?,?,?,0,0,?,?)",
                  (approval, unit_id, tool, WAITING, minutes * 60, now, now))

    def drop(self, approval: str) -> None:
        """The service has not taken the job."""
        self.db.x("DELETE FROM gpu_unit_hours WHERE approval=?", (approval,))
        self._looked.pop(approval, None)

    def _open(self) -> list[dict]:
        return self.db.q("SELECT * FROM gpu_unit_hours WHERE ended_at IS NULL")

    def look(self, jobs: dict[str, dict], waiting: set[str]) -> None:
        """``jobs``: what the service says, by approval. ``waiting``: approvals of which it is not known yet whether the
        service took them. Every other job that it does not name has ended."""
        for row in self._open():
            job = jobs.get(row["approval"])
            if job is not None or row["approval"] not in waiting:
                self._note(row, job)

    def _note(self, row: dict, job: dict | None) -> None:
        """Adds the time since the last look: to ``used`` when the job ran all the time, to ``unsure`` when it ran for a part
        of it that nobody saw. The end decides about the unsure part with the times of the service, which also contain pauses."""
        approval, before, limit, now = row["approval"], row["state"], _limit(row["tool"]), time.monotonic()
        last = self._looked.get(approval)
        passed = now - last if last is not None else _seconds(row["looked_at"], serialize.now_iso())
        passed = limit if passed is None else min(passed, limit)
        ended = job is None or job["state"] in hostgpu.JOB_ENDED
        running = not ended and job["state"] == "running"
        used, unsure = row["used"], row["unsure"]
        if before == RUNNING and running and last is not None and passed <= GAP_SECONDS:
            used += passed
        elif before == RUNNING or (before == WAITING and job is not None and job["started_at"] and (running or ended)):
            unsure += passed
        if not ended:
            self._looked[approval] = now
            self.db.x("UPDATE gpu_unit_hours SET state=?, used=?, unsure=?, looked_at=? WHERE approval=?",
                      (RUNNING if running else WAITING, min(used, limit), min(unsure, limit), serialize.now_iso(), approval))
            return
        whole = _seconds(job["started_at"], job["finished_at"]) if job is not None else None
        total = used + unsure if whole is None else min(max(whole, used), used + unsure)
        self._looked.pop(approval, None)
        self.db.x("UPDATE gpu_unit_hours SET state=?, used=?, unsure=0, ended_at=? WHERE approval=?",
                  (job["state"] if job is not None else "lost", min(total, limit), serialize.now_iso(), approval))

    def away(self) -> None:
        """Use GPU is off: nothing runs until the next look, however long that takes."""
        for row in self._open():
            if row["state"] == AWAY:
                continue
            if row["state"] == RUNNING:
                self._note(row, {"state": "paused", "started_at": ""})
            self.db.x("UPDATE gpu_unit_hours SET state=? WHERE approval=?", (AWAY, row["approval"]))


def _quoted(name: object) -> str:
    return "\"%s\"" % str(name or "")
