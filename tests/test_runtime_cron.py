"""scheduler.py: cron / interval parsing, next-run computation and the scheduler tick."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402

from cybertron import scheduler  # noqa: E402
from cybertron.scheduler import ScheduleError, Scheduler, from_iso, next_run, parse_schedule, to_iso  # noqa: E402


def nxt(expr, *moment):
    return parse_schedule(expr).next_after(datetime(*moment))


class CronParseTests(unittest.TestCase):
    def test_wildcards_lists_ranges_steps(self):
        s = parse_schedule("*/15 9-17 1,15 * 1-5")
        self.assertEqual(sorted(s.minutes), [0, 15, 30, 45])
        self.assertEqual(sorted(s.hours), list(range(9, 18)))
        self.assertEqual(sorted(s.days), [1, 15])
        self.assertEqual(sorted(s.months), list(range(1, 13)))
        self.assertEqual(sorted(s.weekdays), [1, 2, 3, 4, 5])
        self.assertFalse(s.dom_any)
        self.assertFalse(s.dow_any)

    def test_range_with_step_and_open_step(self):
        s = parse_schedule("10-50/20 8-18/5 * * *")
        self.assertEqual(sorted(s.minutes), [10, 30, 50])
        self.assertEqual(sorted(s.hours), [8, 13, 18])
        self.assertEqual(sorted(parse_schedule("5/20 * * * *").minutes), [5, 25, 45])
        self.assertEqual(sorted(parse_schedule("0,30,45-47 * * * *").minutes), [0, 30, 45, 46, 47])

    def test_names_and_sunday_as_7(self):
        s = parse_schedule("0 8 * jan,MAR-may sun,WED-fri")
        self.assertEqual(sorted(s.months), [1, 3, 4, 5])
        self.assertEqual(sorted(s.weekdays), [0, 3, 4, 5])
        self.assertEqual(sorted(parse_schedule("0 0 * * 7").weekdays), [0])
        self.assertEqual(sorted(parse_schedule("0 0 * * 5-7").weekdays), [0, 5, 6])

    def test_aliases_and_whitespace(self):
        self.assertEqual(parse_schedule("  0   9 * *   1-5 ").text, "0 9 * * 1-5")
        self.assertEqual(sorted(parse_schedule("@hourly").minutes), [0])
        self.assertEqual(scheduler.validate_schedule("EVERY  30 m"), "EVERY 30 m")

    def test_invalid(self):
        for bad in ("", "   ", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *",
                    "* * * * 8", "*/0 * * * *", "5-1 * * * *", "a * * * *", "1,,2 * * * *", "0 0 31 2 *",
                    "every", "every 0m", "every 5 weeks", "every -5m", "every 5", "hourly", None, 5):
            with self.assertRaises(ScheduleError, msg=repr(bad)):
                parse_schedule(bad)
        self.assertTrue(issubclass(ScheduleError, ValueError))


class CronNextTests(unittest.TestCase):
    def test_every_minute_and_fixed_time(self):
        self.assertEqual(nxt("* * * * *", 2026, 3, 10, 12, 0, 30), datetime(2026, 3, 10, 12, 1))
        self.assertEqual(nxt("30 9 * * *", 2026, 3, 10, 9, 29), datetime(2026, 3, 10, 9, 30))
        self.assertEqual(nxt("30 9 * * *", 2026, 3, 10, 9, 30), datetime(2026, 3, 11, 9, 30))   # strictly after

    def test_steps_roll_over_hours_and_days(self):
        self.assertEqual(nxt("*/20 * * * *", 2026, 3, 10, 12, 41), datetime(2026, 3, 10, 13, 0))
        self.assertEqual(nxt("0 */6 * * *", 2026, 3, 10, 18, 0), datetime(2026, 3, 11, 0, 0))
        self.assertEqual(nxt("15 8-10 * * *", 2026, 3, 10, 10, 15), datetime(2026, 3, 11, 8, 15))

    def test_weekdays(self):
        # 2026-03-13 is a Friday.
        self.assertEqual(nxt("0 9 * * 1-5", 2026, 3, 13, 9, 0), datetime(2026, 3, 16, 9, 0))
        self.assertEqual(nxt("0 9 * * mon", 2026, 3, 13, 9, 0), datetime(2026, 3, 16, 9, 0))
        self.assertEqual(nxt("0 9 * * 0", 2026, 3, 13, 9, 0), datetime(2026, 3, 15, 9, 0))
        self.assertEqual(nxt("0 9 * * 7", 2026, 3, 13, 9, 0), datetime(2026, 3, 15, 9, 0))
        self.assertEqual(nxt("0 9 * * 6,0", 2026, 3, 13, 9, 0), datetime(2026, 3, 14, 9, 0))

    def test_months_days_and_year_rollover(self):
        self.assertEqual(nxt("0 0 1 * *", 2026, 12, 15, 0, 0), datetime(2027, 1, 1, 0, 0))
        self.assertEqual(nxt("0 12 31 * *", 2026, 4, 1, 0, 0), datetime(2026, 5, 31, 12, 0))
        self.assertEqual(nxt("0 0 29 2 *", 2026, 1, 1, 0, 0), datetime(2028, 2, 29, 0, 0))
        self.assertEqual(nxt("0 6 * 7 *", 2026, 8, 1, 0, 0), datetime(2027, 7, 1, 6, 0))

    def test_day_of_month_or_day_of_week(self):
        # Both restricted → either matches (Vixie cron). 2026-03-13 is a Friday.
        self.assertEqual(nxt("0 0 15 * 5", 2026, 3, 12, 0, 0), datetime(2026, 3, 13, 0, 0))
        self.assertEqual(nxt("0 0 15 * 5", 2026, 3, 13, 0, 0), datetime(2026, 3, 15, 0, 0))
        # A step on '*' counts as restricted, a bare '*' does not.
        self.assertEqual(nxt("0 0 * * 5", 2026, 3, 13, 0, 0), datetime(2026, 3, 20, 0, 0))

    def test_matches(self):
        s = parse_schedule("*/5 9 * * 1-5")
        self.assertTrue(s.matches(datetime(2026, 3, 13, 9, 5)))
        self.assertFalse(s.matches(datetime(2026, 3, 14, 9, 5)))
        self.assertFalse(s.matches(datetime(2026, 3, 13, 9, 6)))


class IntervalTests(unittest.TestCase):
    def test_every_units(self):
        self.assertEqual(parse_schedule("every 30m").interval, timedelta(minutes=30))
        self.assertEqual(parse_schedule("every 2h").interval, timedelta(hours=2))
        self.assertEqual(parse_schedule("every 1d").interval, timedelta(days=1))
        self.assertEqual(parse_schedule("Every 15 minutes").interval, timedelta(minutes=15))
        self.assertEqual(parse_schedule("every 3 hours").kind, "interval")

    def test_next_from_last_run(self):
        now = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(next_run("every 30m", now), now + timedelta(minutes=30))
        self.assertEqual(next_run("every 30m", now, last_run=now - timedelta(minutes=10)), now + timedelta(minutes=20))
        # Overdue: count from now rather than firing a backlog.
        self.assertEqual(next_run("every 30m", now, last_run=now - timedelta(hours=5)), now + timedelta(minutes=30))

    def test_next_run_is_aware_utc_and_iso_round_trips(self):
        now = datetime(2026, 3, 10, 12, 0, 20, tzinfo=timezone.utc)
        due = next_run("*/10 * * * *", now)
        self.assertEqual(due.tzinfo, timezone.utc)
        self.assertEqual(due, datetime(2026, 3, 10, 12, 10, tzinfo=timezone.utc))
        self.assertEqual(from_iso(to_iso(due)), due)
        self.assertEqual(from_iso("2026-03-10T12:10:00.123Z"), due + timedelta(milliseconds=123))
        self.assertIsNone(from_iso("not a date"))
        self.assertIsNone(from_iso(None))
        self.assertIsNone(scheduler.next_run_iso("nope"))
        self.assertTrue(scheduler.next_run_iso("every 5m").endswith("Z"))


class FakeRuntime:
    def __init__(self):
        self.fired = []
        self.blocked = None
        self.fail = False

    def routine_blocked(self, program_id):
        return self.blocked

    async def fire_routine(self, row):
        if self.fail:
            raise RuntimeError("nope")
        self.fired.append(row["id"])


class SchedulerTickTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = S.make_ctx()
        self.rt = FakeRuntime()
        self.sched = Scheduler(self.ctx, self.rt)
        self.now = datetime(2026, 3, 10, 12, 0, 0, tzinfo=timezone.utc)

    def add(self, schedule, enabled=1, next_run_at=None, last_run_at=None):
        return self.ctx.db.x("INSERT INTO routines(program_id, name, schedule, prompt, enabled, last_run_at, next_run_at) "
                             "VALUES(1, 'r', ?, 'do it', ?, ?, ?)", (schedule, enabled, last_run_at, next_run_at))

    def row(self, rid):
        return self.ctx.db.one("SELECT * FROM routines WHERE id=?", (rid,))

    async def test_plans_then_fires_when_due(self):
        rid = self.add("every 10m")
        self.assertEqual(await self.sched.tick(self.now), [])
        self.assertEqual(from_iso(self.row(rid)["next_run_at"]), self.now + timedelta(minutes=10))
        self.assertEqual(await self.sched.tick(self.now + timedelta(minutes=9)), [])
        later = self.now + timedelta(minutes=10, seconds=5)
        self.assertEqual(await self.sched.tick(later), [rid])
        row = self.row(rid)
        self.assertEqual(from_iso(row["last_run_at"]), later)
        self.assertEqual(from_iso(row["next_run_at"]), later + timedelta(minutes=10))
        self.assertEqual(await self.sched.tick(later + timedelta(seconds=30)), [])

    async def test_overdue_fires_once(self):
        rid = self.add("*/5 * * * *", next_run_at=to_iso(self.now - timedelta(hours=3)))
        self.assertEqual(await self.sched.tick(self.now), [rid])
        self.assertEqual(await self.sched.tick(self.now + timedelta(seconds=20)), [])
        self.assertGreater(from_iso(self.row(rid)["next_run_at"]), self.now)

    async def test_disabled_invalid_and_blocked(self):
        off = self.add("every 1m", enabled=0, next_run_at=to_iso(self.now - timedelta(minutes=5)))
        bad = self.add("whenever")
        blocked = self.add("every 1m", next_run_at=to_iso(self.now - timedelta(minutes=5)))
        self.rt.blocked = "program is paused"
        self.assertEqual(await self.sched.tick(self.now), [])
        self.assertIsNone(self.row(off)["next_run_at"])
        self.assertEqual(self.row(bad)["last_status"], "error")
        # Skipped, not postponed forever: it moved on to the next slot without running.
        self.assertGreater(from_iso(self.row(blocked)["next_run_at"]), self.now)
        self.assertIsNone(self.row(blocked)["last_run_at"])
        self.assertEqual(self.rt.fired, [])

    async def test_schedule_edit_replans_and_failure_is_recorded(self):
        rid = self.add("every 1d")
        await self.sched.tick(self.now)
        self.ctx.db.x("UPDATE routines SET schedule='every 5m' WHERE id=?", (rid,))
        await self.sched.tick(self.now)
        self.assertEqual(from_iso(self.row(rid)["next_run_at"]), self.now + timedelta(minutes=5))
        self.rt.fail = True
        self.assertEqual(await self.sched.tick(self.now + timedelta(minutes=6)), [])
        self.assertEqual(self.row(rid)["last_status"], "error")

    async def test_start_and_close(self):
        sched = Scheduler(self.ctx, self.rt, poll_seconds=0.01)
        rid = self.add("every 1m", next_run_at=to_iso(datetime.now(timezone.utc) - timedelta(minutes=1)))
        await sched.start()
        await S.wait_until(lambda: self.rt.fired == [rid])
        await sched.close()


if __name__ == "__main__":
    unittest.main()
