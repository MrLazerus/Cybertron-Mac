"""Routine schedules and the scheduler loop (SPEC 4.7 "Routines").

Two schedule syntaxes:

* 5-field cron — ``minute hour day-of-month month day-of-week`` with ``*``, lists (``1,15``),
  ranges (``1-5``), steps (``*/10``, ``8-18/2``, ``5/15``), month/day names (``jan``, ``mon``)
  and ``7`` as Sunday. As in Vixie cron, when both day-of-month and day-of-week are restricted
  a day matches if *either* does. Evaluated in the server's local time zone; when clocks go
  back, the repeated hour counts twice (see :func:`_next_cron`).
* ``every <N>(m|h|d)`` — a fixed interval measured from the previous run.

Pure helpers (usable by API validation): :func:`parse_schedule`, :func:`validate_schedule`,
:func:`next_run`. :class:`Scheduler` polls the ``routines`` table and fires due routines through
``Runtime``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .api_util import maintenance

log = logging.getLogger("cybertron.scheduler")

POLL_SECONDS = 20
MAX_INTERVAL_MINUTES = 366 * 24 * 60

_MONTHS = {name: i for i, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_DAYS = {name: i for i, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}
_FIELDS = (            # name, min, max, names
    ("minute", 0, 59, None),
    ("hour", 0, 23, None),
    ("day-of-month", 1, 31, None),
    ("month", 1, 12, _MONTHS),
    ("day-of-week", 0, 7, _DAYS),
)
_EVERY_RE = re.compile(
    r"^every\s+(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$", re.IGNORECASE)
_ALIASES = {
    "@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *",
}


class ScheduleError(ValueError):
    """The schedule string is not valid."""


def _value(token: str, lo: int, hi: int, names: dict | None, field: str) -> int:
    token = token.strip().lower()
    if names and token in names:
        return names[token]
    if not token.isdigit():
        raise ScheduleError("%s: '%s' is not a number" % (field, token))
    value = int(token)
    if not lo <= value <= hi:
        raise ScheduleError("%s: %d is outside %d-%d" % (field, value, lo, hi))
    return value


def _parse_field(text: str, lo: int, hi: int, names: dict | None, field: str) -> tuple[frozenset[int], bool]:
    """Returns (allowed values, is_wildcard)."""
    values: set[int] = set()
    wildcard = False
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ScheduleError("%s: empty list item" % field)
        base, slash, step_text = part.partition("/")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) < 1:
                raise ScheduleError("%s: bad step '%s'" % (field, step_text))
            step = int(step_text)
        if base in ("*", "?"):
            start, end = lo, hi
            if not slash:
                wildcard = True
        elif "-" in base:
            left, _, right = base.partition("-")
            start = _value(left, lo, hi, names, field)
            end = _value(right, lo, hi, names, field)
            if end < start:
                raise ScheduleError("%s: range %s runs backwards" % (field, base))
        else:
            start = _value(base, lo, hi, names, field)
            end = hi if slash else start        # "5/15" = from 5 to the end, every 15
        values.update(range(start, end + 1, step))
    if not values:
        raise ScheduleError("%s: matches nothing" % field)
    return frozenset(values), wildcard


@dataclass(frozen=True)
class CronSchedule:
    minutes: frozenset
    hours: frozenset
    days: frozenset
    months: frozenset
    weekdays: frozenset          # 0 = Sunday … 6 = Saturday
    dom_any: bool
    dow_any: bool
    text: str = ""

    kind = "cron"

    def _day_ok(self, moment: datetime) -> bool:
        dom = moment.day in self.days
        dow = ((moment.weekday() + 1) % 7) in self.weekdays     # Python: Monday = 0
        if self.dom_any and self.dow_any:
            return True
        if self.dom_any:
            return dow
        if self.dow_any:
            return dom
        return dom or dow

    def matches(self, moment: datetime) -> bool:
        return (moment.minute in self.minutes and moment.hour in self.hours
                and moment.month in self.months and self._day_ok(moment))

    def next_after(self, after: datetime, last_run: datetime | None = None) -> datetime:
        """First matching minute strictly after ``after`` (naive datetimes = local time)."""
        moment = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = moment + timedelta(days=366 * 8)        # covers Feb 29 on a given weekday
        while moment < limit:
            if moment.month not in self.months:
                year, month = (moment.year + 1, 1) if moment.month == 12 else (moment.year, moment.month + 1)
                moment = moment.replace(year=year, month=month, day=1, hour=0, minute=0)
                continue
            if not self._day_ok(moment):
                moment = (moment + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if moment.hour not in self.hours:
                moment = (moment + timedelta(hours=1)).replace(minute=0)
                continue
            if moment.minute not in self.minutes:
                moment += timedelta(minutes=1)
                continue
            return moment
        raise ScheduleError("schedule '%s' never fires" % self.text)


@dataclass(frozen=True)
class IntervalSchedule:
    interval: timedelta
    text: str = ""

    kind = "interval"

    def next_after(self, after: datetime, last_run: datetime | None = None) -> datetime:
        """``last_run + interval`` when that is still ahead, otherwise ``after + interval``."""
        if last_run is not None:
            due = last_run + self.interval
            if due > after:
                return due
        return after + self.interval


def parse_schedule(text: str) -> CronSchedule | IntervalSchedule:
    """Parse a schedule string; raises :class:`ScheduleError` (a ``ValueError``) when invalid."""
    if not isinstance(text, str) or not text.strip():
        raise ScheduleError("schedule is empty")
    raw = " ".join(text.strip().split())
    match = _EVERY_RE.match(raw)
    if match:
        count = int(match.group(1))
        unit = match.group(2)[0].lower()
        minutes = count * {"m": 1, "h": 60, "d": 1440}[unit]
        if minutes < 1:
            raise ScheduleError("interval must be at least 1 minute")
        if minutes > MAX_INTERVAL_MINUTES:
            raise ScheduleError("interval is too long")
        return IntervalSchedule(timedelta(minutes=minutes), raw)
    if raw.lower().startswith("every"):
        raise ScheduleError("use 'every <N>m', 'every <N>h' or 'every <N>d'")
    raw = _ALIASES.get(raw.lower(), raw)
    fields = raw.split(" ")
    if len(fields) != 5:
        raise ScheduleError("cron needs 5 fields (minute hour day month weekday) or 'every <N>m'")
    parsed = [_parse_field(value, lo, hi, names, name)
              for value, (name, lo, hi, names) in zip(fields, _FIELDS)]
    weekdays = frozenset(day % 7 for day in parsed[4][0])
    schedule = CronSchedule(parsed[0][0], parsed[1][0], parsed[2][0], parsed[3][0], weekdays,
                            dom_any=parsed[2][1], dow_any=parsed[4][1], text=raw)
    if schedule.dow_any:
        # A date that cannot exist (e.g. "0 0 31 2 *") would never fire.
        longest = {1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30, 7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}
        if not any(day <= longest[month] for month in schedule.months for day in schedule.days):
            raise ScheduleError("that day never occurs in the chosen month(s)")
    return schedule


def validate_schedule(text: str) -> str:
    """Returns the normalised schedule string or raises :class:`ScheduleError`."""
    return parse_schedule(text).text


# -- time helpers -----------------------------------------------------------------------------

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.astimezone()            # naive = local
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_iso(text: Any) -> datetime | None:
    """Parse a stored ISO timestamp into an aware UTC datetime (None when missing/invalid)."""
    if not text or not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def next_run(schedule: str | CronSchedule | IntervalSchedule, after: datetime | None = None,
             last_run: datetime | None = None) -> datetime:
    """Next fire time (aware, UTC) after ``after`` (default: now). Cron is evaluated in local
    time, so "0 9 * * *" means 9 o'clock on the machine's clock."""
    parsed = parse_schedule(schedule) if isinstance(schedule, str) else schedule
    after = after or utc_now()
    if after.tzinfo is None:
        after = after.astimezone()
    if parsed.kind == "interval":
        if last_run is not None and last_run.tzinfo is None:
            last_run = last_run.astimezone()
        return parsed.next_after(after, last_run).astimezone(timezone.utc)
    return _next_cron(parsed, after.astimezone(timezone.utc))


_DST_WINDOW = timedelta(hours=3)        # wider than any real UTC-offset change


def _wall_instants(wall: datetime) -> list[datetime]:
    """The UTC instant(s) at which the local clock shows the naive time ``wall``.

    Normally one. Two when clocks were set back and that wall time occurs twice (fold 0 and 1).
    A wall time skipped by a spring-forward never occurs; it is mapped to the same clock reading
    taken with the offset from before the jump, i.e. it shifts forward past the gap.
    """
    out: list[datetime] = []
    for fold in (0, 1):
        instant = wall.replace(fold=fold).astimezone(timezone.utc)
        if instant.astimezone().replace(tzinfo=None) == wall and instant not in out:
            out.append(instant)
    return out or [wall.replace(fold=0).astimezone(timezone.utc)]


def _next_cron(parsed: CronSchedule, after: datetime) -> datetime:
    """First instant strictly after ``after`` (aware UTC) whose local wall time matches.

    The search itself runs on naive local time (fast for sparse schedules), but a naive time is
    not an instant: on the night clocks go back one hour of wall time happens twice. So the
    search starts a little *before* ``after``'s wall time, every hit is turned into its real
    instant(s), and the earliest one after ``after`` wins. Consequences, chosen deliberately:
    a wildcard/step schedule keeps its rhythm through the repeated hour, a fixed time inside
    the repeated hour ("30 1 * * *") fires in both passes on that one night, and the result is
    always > ``after`` (the scheduler relies on that to never re-fire in a loop).
    """
    local = after.astimezone().replace(tzinfo=None)
    cursor = local - _DST_WINDOW
    best: datetime | None = None
    while True:
        wall = parsed.next_after(cursor)
        for instant in _wall_instants(wall):
            if instant > after and (best is None or instant < best):
                best = instant
        if wall > local + _DST_WINDOW and best is not None:
            return best
        cursor = wall


def next_run_iso(schedule: str, after: datetime | None = None, last_run: datetime | None = None) -> str | None:
    """Convenience for API code: ISO string of the next run, or None if the schedule is invalid."""
    try:
        return to_iso(next_run(schedule, after, last_run))
    except ScheduleError:
        return None


# -- scheduler loop ---------------------------------------------------------------------------

class Scheduler:
    """Polls ``routines`` and fires the due ones via ``runtime.fire_routine(row)``.

    ``next_run_at`` in the table is authoritative once computed; it is recomputed whenever a
    routine's schedule text or enabled flag changes (the API just writes the row). A routine that
    was due while the server was down fires once, then returns to its normal rhythm.
    """

    def __init__(self, ctx: Any, runtime: Any, poll_seconds: float = POLL_SECONDS):
        self.ctx = ctx
        self.runtime = runtime
        self.poll_seconds = poll_seconds
        self._task: asyncio.Task | None = None
        self._seen: dict[int, tuple] = {}       # routine id -> (schedule, enabled) last planned
        self._wake = asyncio.Event()

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._loop(), name="cybertron-scheduler")

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def poke(self) -> None:
        """Re-plan now (e.g. right after a routine was edited)."""
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler tick failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def tick(self, now: datetime | None = None) -> list[int]:
        """Plan and fire. Returns the ids of the routines fired in this tick."""
        if maintenance(self.ctx):
            return []                   # nothing may be written now: what comes due runs a little later
        now = now or utc_now()
        db = self.ctx.db
        fired: list[int] = []
        rows = db.q("SELECT * FROM routines ORDER BY id")
        alive = set()
        for row in rows:
            rid = row["id"]
            alive.add(rid)
            enabled = bool(row.get("enabled"))
            signature = (row.get("schedule") or "", enabled)
            if not enabled:
                if row.get("next_run_at") is not None:
                    db.x("UPDATE routines SET next_run_at=NULL WHERE id=?", (rid,))
                self._seen[rid] = signature
                continue
            try:
                schedule = parse_schedule(row.get("schedule") or "")
            except ScheduleError as exc:
                if self._seen.get(rid) != signature:
                    log.warning("routine %s has an invalid schedule %r: %s", rid, row.get("schedule"), exc)
                    db.x("UPDATE routines SET next_run_at=NULL, last_status='error' WHERE id=?", (rid,))
                self._seen[rid] = signature
                continue
            last_run = from_iso(row.get("last_run_at"))
            due = from_iso(row.get("next_run_at"))
            changed = rid in self._seen and self._seen[rid] != signature
            if due is None or changed:
                due = next_run(schedule, now, last_run if schedule.kind == "interval" and not changed else None)
                db.x("UPDATE routines SET next_run_at=? WHERE id=?", (to_iso(due), rid))
            self._seen[rid] = signature
            if due > now:
                continue
            # Due. Advance first so a failure cannot make it fire in a tight loop.
            upcoming = next_run(schedule, now, now if schedule.kind == "interval" else None)
            skip = self.runtime.routine_blocked(row["program_id"])
            if skip:
                db.x("UPDATE routines SET next_run_at=? WHERE id=?", (to_iso(upcoming), rid))
                log.info("routine %s skipped: %s", rid, skip)
                continue
            # Never stack a firing on top of an earlier one that is still queued or running.
            busy = getattr(self.runtime, "routine_busy", None)
            skip = busy(row["program_id"], rid) if busy is not None else None
            if skip:
                db.x("UPDATE routines SET next_run_at=?, last_status='skipped: busy' WHERE id=?",
                     (to_iso(upcoming), rid))
                log.info("routine %s skipped: %s", rid, skip)
                continue
            db.x("UPDATE routines SET next_run_at=?, last_run_at=? WHERE id=?",
                 (to_iso(upcoming), to_iso(now), rid))
            try:
                await self.runtime.fire_routine(row)
                fired.append(rid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("routine %s failed to start: %s", rid, exc)
                db.x("UPDATE routines SET last_status='error' WHERE id=?", (rid,))
        for rid in list(self._seen):
            if rid not in alive:
                del self._seen[rid]
        return fired
