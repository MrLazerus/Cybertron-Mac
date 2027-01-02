"""GPU hours of a unit: who may ask for a job in its name, in which runs, what counts, and what never does."""

from __future__ import annotations

import json
import unittest
from unittest import mock

import gpu_support as G
import test_runtime_support as S
import test_team_managers as T
from test_team_messages import DONE, inbox

from cybertron import gpu_tools, gpu_units, serialize, team_messages
from cybertron.api_util import ApiError
from cybertron.db import Database
from cybertron.gpu import GpuError
from cybertron.gpu_units import Units
from cybertron_common import hostgpu

DAY = 24 * 3600


class UnitCase(G.GpuCase):
    """Scout manages the unit Coding, which has no GPU hours yet."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.db, self.units = self.ctx.db, self.gpu.units
        self.unit = (await self.change({"op": "unit.add", "name": "Coding", "manager_id": self.program["id"]}))["created"]["unit_ids"][0]
        self.train = {**G.TRAIN, "unit": str(self.unit)}

    async def change(self, *changes):
        revision = (await self.call("GET", "/api/teams"))["revision"]
        return await self.call("POST", "/api/teams/changes", {"revision": revision, "changes": list(changes)})

    async def hours(self, hours, expect=200):
        return await self.call("PUT", "/api/gpu/units/%d" % self.unit, {"hours": hours}, expect=expect)

    async def shown(self):
        return next(one for one in (await self.call("GET", "/api/gpu/units"))["units"] if one["id"] == str(self.unit))

    def row(self):
        return self.db.one("SELECT * FROM programs WHERE id=?", (self.program["id"],))

    def used(self, hours, at=None):
        """As if a job had run for so long."""
        self.db.x("INSERT INTO gpu_unit_hours(approval, unit_id, tool, state, estimate, used, unsure, ended_at) VALUES(?,?,?,?,0,?,0,?)",
                  ("old-%d" % self.db.one("SELECT COUNT(*) AS n FROM gpu_unit_hours")["n"], self.unit, "gpu_fuse", "done", hours * 3600, at or serialize.now_iso()))


class RouteTests(UnitCase):
    async def test_none_by_default_and_only_the_owner_sets_them(self):
        self.assertEqual(await self.shown(), {"id": str(self.unit), "name": "Coding", "hours": None, "used_hours": 0, "queued_hours": 0})
        answer = await self.hours(2.5)
        self.assertEqual(answer["units"][0]["hours"], 2.5)
        for bad in (-1, 169, "3", True, [], 1e400):
            await self.hours(bad, expect=400)
        await self.call("PUT", "/api/gpu/units/%d" % self.unit, {}, expect=400)
        for unknown in ("999", "x", "0", "9" * 30, "%C2%B2"):
            await self.call("PUT", "/api/gpu/units/" + unknown, {"hours": 1}, expect=404)
        self.assertEqual((await self.shown())["hours"], 2.5)
        for nothing in (0, None):
            await self.hours(3)
            await self.hours(nothing)
            self.assertIsNone((await self.shown())["hours"])
        entries = [json.loads(one["detail"]) if isinstance(one["detail"], str) else one["detail"] for one in await self.audit() if one["action"] == "gpu.budget_set"]
        self.assertIn({"unit_id": self.unit, "unit": "Coding", "hours": 2.5}, entries)
        texts = [one["text"] for one in (await self.call("GET", "/api/gpu/log"))["entries"]]
        self.assertIn("GPU hours of the unit Coding: 2.5 in 7 days", texts)
        self.assertIn("GPU hours of the unit Coding: none", texts)

    async def test_only_from_the_address_of_this_computer(self):
        with mock.patch("cybertron.api_gpu.require_switch_host", side_effect=ApiError(403, "no")):
            await self.hours(2, expect=403)
            await self.hours(None)              # less is always possible

    async def test_open_pages_hear_of_it(self):
        with mock.patch.object(self.ctx.events, "publish") as publish:
            await self.hours(2)
        self.assertIn(mock.call("gpu.updated", {}), publish.call_args_list)


class AskingTests(UnitCase):
    async def refused(self, word, **more):
        """The program is told why, and the owner is not asked."""
        card = await self.run_tool("gpu_lora_train", {**self.train, **more}, decision=None)
        self.assertEqual(card["status"], "error", card)
        self.assertIn(word, card["result"])
        self.assertEqual(self.db.q("SELECT * FROM approvals WHERE tool='gpu_lora_train'"), [])

    async def test_what_the_owner_is_not_asked(self):
        await self.with_dataset()
        await self.refused("has no GPU hours")
        await self.hours(1)
        self.used(1)
        await self.refused("1 are used")
        await self.hours(10)
        for unit in ("999", "x", "0", "01"):
            await self.refused("do not manage a unit", unit=unit)
        other = await self.make_program("Other")
        await self.change({"op": "unit.update", "id": self.unit, "manager_id": other["id"]},
                          {"op": "member.add", "unit_id": self.unit, "program_id": self.program["id"]})
        await self.refused("do not manage a unit")              # a member is no manager
        await self.change({"op": "unit.update", "id": self.unit, "manager_id": None})
        await self.refused("do not manage a unit")
        await self.change({"op": "unit.delete", "id": self.unit})
        await self.refused("do not manage a unit")
        self.assertEqual((await self.run_tool("gpu_lora_train", G.TRAIN))["status"], "ok")      # its own job needs no unit

    async def test_a_job_for_the_unit(self):
        await self.with_dataset()
        await self.hours(2)
        self.used(0.5)
        await self.script(("gpu_lora_train", self.train))
        await self.say(wait=False)
        approval = await self.question()
        self.assertIn("for the unit Coding", approval["gpu"]["title"])
        facts = dict(approval["gpu"]["facts"])
        self.assertTrue(facts["GPU hours of the unit"].startswith("0.5 of 2 used"), facts)
        self.assertEqual(facts["The result"], "belongs to Scout")
        self.assertEqual((await self.shown())["queued_hours"], 0)           # a question takes nothing
        self.sim.step = 5
        await self.decide(approval)
        await self.quiet()
        self.assertEqual(self.sim.jobs[0]["unit"], str(self.unit))
        planned = (await self.shown())["queued_hours"]
        self.assertAlmostEqual(planned, approval["gpu"]["minutes"] / 60, 1)
        self.assertGreater(planned, 0)
        status = json.loads((await self.run_tool("gpu_capabilities", {}, decision=None))["result"])
        self.assertEqual(status["units_you_manage"][0]["unit"], str(self.unit))
        self.assertEqual(status["units_you_manage"][0]["waiting_or_running"], planned)
        self.sim.step = 0.02
        self.sim._finish(self.sim.jobs[0])
        await S.wait_until(lambda: self.units.taken(self.unit)[1] == 0)
        self.assertEqual((await self.shown())["used_hours"], 0.5)           # it ran for a moment only, and that is what counts

    async def test_everything_is_looked_at_again_after_the_yes(self):
        await self.with_dataset()

        async def less():
            await self.hours(0.001)

        async def none():
            await self.hours(None)

        async def manager():
            await self.change({"op": "unit.update", "id": self.unit, "manager_id": None})

        async def another_job():
            self.used(9.999)

        async def deleted():
            await self.change({"op": "unit.delete", "id": self.unit})

        for event in (less, none, another_job, manager, deleted):
            with self.subTest(event.__name__):
                self.db.x("DELETE FROM gpu_unit_hours")
                await self.hours(10)
                await self.script(("gpu_lora_train", self.train))
                await self.say(wait=False)
                approval = await self.question()
                await event()
                await self.decide(approval)
                await self.quiet()
                self.assertEqual((await self.tools())[-1]["status"], "error")
                self.assertEqual(self.asked_host("submit"), [])
                if event is manager:
                    await self.change({"op": "unit.update", "id": self.unit, "manager_id": self.program["id"]})
        self.assertEqual(self.db.q("SELECT * FROM gpu_jobs"), [])

    async def test_a_new_name_changes_nothing(self):
        self.used(1)
        await self.hours(2)
        await self.change({"op": "unit.update", "id": self.unit, "name": "Research"})
        shown = await self.shown()
        self.assertEqual((shown["name"], shown["hours"], shown["used_hours"]), ("Research", 2, 1))

    async def test_another_manager_gets_no_new_hours(self):
        self.used(2)
        await self.hours(2)
        other = await self.make_program("Other")
        await self.change({"op": "unit.update", "id": self.unit, "manager_id": other["id"]})
        with self.assertRaisesRegex(GpuError, "2 are used"):
            self.units.room(self.db.one("SELECT * FROM programs WHERE id=?", (other["id"],)), str(self.unit), 1)
        await self.call("DELETE", "/api/programs/%d" % other["id"])
        self.assertEqual((await self.shown())["used_hours"], 2)

    async def test_a_paused_unit_and_one_above_it(self):
        await self.hours(2)
        above = (await self.change({"op": "unit.add", "name": "Company"}))["created"]["unit_ids"][0]
        await self.change({"op": "unit.update", "id": self.unit, "parent_id": above})
        self.units.room(self.row(), str(self.unit), 1)
        for unit, name in ((self.unit, "Coding"), (above, "Company")):
            await self.call("POST", "/api/teams/units/%d/pause" % unit, {})
            with self.assertRaisesRegex(GpuError, '"%s" is paused' % name):
                self.units.room(self.row(), str(self.unit), 1)
            await self.call("POST", "/api/teams/units/%d/resume" % unit, {})
        self.units.room(self.row(), str(self.unit), 1)

    async def test_a_reset_ends_its_jobs(self):
        await self.with_dataset()
        await self.hours(2)
        self.sim.step = 5
        await self.run_tool("gpu_lora_train", self.train)
        await self.call("POST", self.url + "/reset", {})
        self.assertEqual(self.sim.jobs[0]["state"], "cancelled")
        await S.wait_until(lambda: self.units.taken(self.unit) == (0, 0))           # it had not begun


class RunTests(T.ManagerCase, G.GpuCase):
    """In which runs a manager can ask."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        top = await self.org("Atlas")
        self.unit = (await self.change({"op": "unit.add", "name": "Below", "parent_id": top, "manager_id": self.ids["Atlas"]}))["created"]["unit_ids"][0]
        await self.call("PUT", "/api/gpu/units/%d" % self.unit, {"hours": 2})
        await self.put_program("Atlas", host_gpu_tools=True)
        await self.turn_on()
        self.sim.datasets["atlas/mine"] = {"data": G.EXAMPLES, "size": len(G.EXAMPLES)}

    async def test_a_task_from_the_user_by_way_of_another_program(self):
        self.plays["Atlas"] = [inbox(), *({"content": "", "tool_calls": [S.tool_call("gpu_lora_train", args, "g%d" % n)]} for n, args in enumerate(
            (G.TRAIN, {**G.TRAIN, "unit": str(self.unit)}))), DONE]
        await self.tell("Nova", T.task("atlas"), DONE, wait=False)
        await self.until(lambda: self.db.one("SELECT 1 AS n FROM approvals WHERE status='pending'"))
        (approval,) = (await self.call("GET", "/api/approvals"))["approvals"]
        self.assertEqual(approval["program_id"], self.ids["Atlas"])
        self.assertEqual(approval["gpu"]["details"]["unit"], str(self.unit))
        self.assertEqual(approval["origin"]["messages"][0]["name"], "Nova")     # the card says who is behind it
        cards = [json.loads(row["tool"]) for row in self.db.q("SELECT tool FROM messages WHERE program_id=? AND tool IS NOT NULL ORDER BY id", (self.ids["Atlas"],))]
        self.assertEqual([card["result"] for card in cards if card["name"] == "gpu_lora_train" and card["status"] == "error"], [gpu_tools.NOT_BY_ITSELF])
        await self.decide(approval)
        await self.until(lambda: self.sim.jobs)
        self.assertEqual(self.sim.jobs[0]["program"], "atlas")

    def may(self, run, source, name="gpu_lora_train", **args):
        state = self.runtime._state(self.ids["Atlas"])
        state.team = run
        try:
            return self.runtime._gpu_refused(state, name, source, args) == ""
        finally:
            state.team = None

    async def test_every_kind_of_run(self):
        chains = {by: self.db.x("INSERT INTO team_chains(started_by, state) VALUES(?, 'open')", (by,)) for by in ("user", "routine")}
        unit = {"unit": str(self.unit)}
        for by, level, wanted in (("user", "full", True), ("user", "read", False), ("routine", "full", False)):
            run = self.wake_run("Atlas", level, chain=chains[by])
            self.assertEqual(self.may(run, "team", **unit), wanted, (by, level))
            self.assertFalse(self.may(run, "team"))
            for name in ("gpu_dataset_upload", "gpu_artifact_fetch"):       # these two belong to no unit
                self.assertFalse(self.may(run, "team", name, **unit))
        self.assertFalse(self.may(self.wake_run("Atlas", "full", chain=999), "team", **unit))
        self.assertFalse(self.may(None, "routine", **unit))
        self.assertFalse(self.may(None, "team", **unit))
        with mock.patch.object(self.msgs, "protected", return_value=True):      # a run of its own that has read a message
            for by, wanted in (("user", True), ("routine", False)):
                own = team_messages.TeamRun(self.ids["Atlas"], team_messages.OWN, by)
                self.assertEqual(self.may(own, by, **unit), wanted)
                self.assertFalse(self.may(own, by))
        state = self.runtime._state(self.ids["Atlas"])
        state.run_routines = {1}
        self.assertFalse(self.may(self.wake_run("Atlas", "full", chain=chains["user"]), "team", **unit))
        state.run_routines = set()


class CountingTests(unittest.TestCase):
    """What a job costs, with a clock of its own."""

    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.unit = self.db.x("INSERT INTO team_units(name, manager_id) VALUES('Coding', 1)")
        self.now = 1_800_000_000.0          # of the calendar; the other one only goes forward
        self.steady = 1000.0
        for patch in (mock.patch.object(gpu_units.time, "monotonic", lambda: self.steady),
                      mock.patch.object(serialize, "now_iso", lambda: self.stamp()),
                      mock.patch.object(serialize, "now_iso_ago", lambda seconds: self.stamp(-seconds))):
            patch.start()
            self.addCleanup(patch.stop)
        self.units = Units(self.db)

    def stamp(self, seconds=0.0):
        return gpu_units.datetime.fromtimestamp(self.now + seconds, gpu_units.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def wait(self, seconds):
        self.now += seconds
        self.steady += seconds

    def begin(self, minutes=30.0, tool="gpu_lora_train"):
        self.job = {"state": "queued", "started_at": "", "finished_at": ""}
        self.units.reserve("a1", self.unit, tool, minutes)

    def look(self, state=None):
        if state:
            self.job["state"] = state
            if state == "running":
                self.job["started_at"] = self.job["started_at"] or self.stamp()
            if state in hostgpu.JOB_ENDED:
                self.job["finished_at"] = self.stamp()
        self.units.look({"a1": self.job}, set())

    def run_for(self, seconds, every=5):
        for _ in range(int(seconds / every)):
            self.wait(every)
            self.look()

    def taken(self):
        return tuple(round(hours * 3600) for hours in self.units.taken(self.unit))

    def test_the_real_time_replaces_the_estimate(self):
        self.begin()
        self.assertEqual(self.taken(), (0, 1800))
        self.run_for(600)                           # waiting costs nothing
        self.look("running")
        self.run_for(300)
        self.assertEqual(self.taken(), (0, 1800))
        self.wait(5)
        self.look("done")
        self.assertEqual(self.taken(), (305, 0))

    def test_longer_than_the_estimate(self):
        self.begin(minutes=1)
        self.look("running")
        self.run_for(600)
        self.assertGreaterEqual(self.taken()[1], 600)
        self.wait(5)
        self.look("failed")
        self.assertEqual(self.taken(), (605, 0))

    def test_a_pause_costs_nothing(self):
        self.begin()
        self.look("running")
        self.run_for(100)
        self.look("paused")
        self.run_for(DAY)
        self.look("running")
        self.run_for(100)
        self.look("done")
        self.assertAlmostEqual(self.taken()[0], 200, delta=15)

    def test_while_use_gpu_is_off(self):
        self.begin()
        self.look("running")
        self.run_for(100)
        self.units.away()
        self.wait(2 * DAY)
        self.units.away()
        self.look("running")
        self.run_for(100)
        self.look("done")
        self.assertAlmostEqual(self.taken()[0], 200, delta=15)

    def test_cancelled_before_it_began(self):
        self.begin()
        self.run_for(100)
        self.look("cancelled")
        self.assertEqual(self.taken(), (0, 0))

    def test_the_server_was_away(self):
        """A job that ran to its end meanwhile: the times of the service say how long."""
        self.begin()
        self.look("running")
        self.run_for(100)
        began = self.job["started_at"]
        self.wait(1000)
        self.look("done")
        ended = self.job["finished_at"]
        self.db.x("UPDATE gpu_unit_hours SET ended_at=NULL, state='running', used=100, looked_at=?", (self.stamp(-1000),))
        self.wait(10 * 3600)
        self.units = Units(self.db)                 # a new server knows only what is written down
        self.job.update(started_at=began, finished_at=ended)
        self.look()
        self.assertEqual(self.taken(), (1100, 0))

    def test_a_short_job_between_two_looks(self):
        self.begin()
        self.look()
        self.wait(1)
        self.job["started_at"] = self.stamp()
        self.wait(3)
        self.look("done")
        self.assertEqual(self.taken(), (3, 0))

    def test_never_more_than_a_job_may_take(self):
        self.begin(tool="gpu_fuse")
        self.look("running")
        self.wait(30 * DAY)
        self.units.look({}, set())                  # and the service no longer knows it
        self.assertEqual(self.taken(), (3600, 0))

    def test_an_unclear_one_goes_on_counting(self):
        self.begin()
        self.units.look({}, {"a1"})
        self.assertEqual(self.taken(), (0, 1800))
        self.units.drop("a1")
        self.assertEqual(self.taken(), (0, 0))

    def test_the_clock(self):
        self.begin()
        self.look("running")
        self.now -= 3 * DAY                         # set back while it runs
        self.run_for(100)
        self.look("done")
        self.assertEqual(self.taken(), (100, 0))
        self.now -= 5 * DAY                         # set back after it: that gives no new hours
        self.assertEqual(self.taken(), (100, 0))
        self.now -= 1000 * DAY                      # a clock that was far ahead does not block the unit for years
        self.assertEqual(self.taken(), (100, 0))
        self.wait(6.9 * DAY)
        self.assertEqual(self.taken(), (100, 0))
        self.wait(0.2 * DAY)
        self.assertEqual(self.taken(), (0, 0))

    def test_old_rows_go_and_so_do_hours_of_deleted_units(self):
        self.units.set_hours(self.unit, 5)
        self.begin()
        self.look("done")
        self.wait(20 * DAY)
        Units(self.db)
        self.assertEqual(len(self.db.q("SELECT * FROM gpu_unit_hours")), 1)
        self.wait(20 * DAY)
        self.db.x("DELETE FROM team_units")
        Units(self.db)
        self.assertEqual((self.db.q("SELECT * FROM gpu_unit_hours"), self.db.q("SELECT * FROM gpu_unit_budgets")), ([], []))


if __name__ == "__main__":
    unittest.main()
