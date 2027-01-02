"""Empty space and upgrades (SPEC 4.6 "Storage", 12): the backup gets smaller when that is quick, and nothing about
it ever keeps an upgrade from starting for good."""

from __future__ import annotations

import time
import unittest
from unittest import mock

from cybertron import api_update
from cybertron import db as dbmod
from cybertron import storage as storagemod
from storage_support import HOLDING, MB, Filler, old_kind_of_file
from test_update_api import BUSY, Case


class UpgradeCase(Case):
    converted = True

    async def asyncSetUp(self):
        await super().asyncSetUp()
        if not self.converted:
            (self.tmp / "data").mkdir()
            old_kind_of_file(self.tmp / "data/grid.db")
        await self.boot()
        await self.check()
        self.world.calls.clear()

    async def boot(self, *args):
        await super().boot(*args)
        self.storage, self.db = self.ctx.storage, self.ctx.db
        self.storage.look_seconds, self.storage.worth = 0.05, {"steps": MB, "full": MB}
        self.storage.keep_free = self.storage.spare = 1
        self.fill = Filler(self.db)

    async def until(self, check, what):
        import asyncio
        end = time.monotonic() + 20
        while not check():
            self.assertLess(time.monotonic(), end, what)
            await asyncio.sleep(0.01)

    def holding(self):
        script = self.tmp / "holding.py"
        script.write_text(HOLDING)
        patch = mock.patch.object(storagemod, "HELPER", script)
        patch.start()
        self.addCleanup(patch.stop)


class BeforeBackupTests(UpgradeCase):
    async def test_an_idle_grid_gives_it_back_first(self):
        self.fill.empty_space(4)
        note = (await self.call("GET", "/api/update"))["storage"]
        self.assertTrue(note["first"] and note["empty_bytes"] > 3 * MB)
        status = await self.apply()
        self.assertEqual((status["state"], status["preparing"], status["running"]), ("waiting", "space", []))
        self.assertEqual(self.world.commands(), ["update-wait v0.3.0"])
        await self.tick()
        self.assertTrue(self.storage.job.before_upgrade)
        self.assertEqual((await self.status())["preparing"], "space")
        await self.until(lambda: self.storage.job is None, "the steps end")
        self.assertEqual(self.db.space()["free_bytes"], 0)
        # It looks at once, and not at the next round, which is an hour away in these tests.
        await self.until(lambda: len(self.world.commands()) > 1, "the upgrade starts")
        self.assertEqual(self.world.commands(), ["update-wait v0.3.0", "update-apply v0.3.0"])
        self.assertTrue(self.storage.results[-1]["before_upgrade"])

    async def test_after_the_programs(self):
        self.fill.empty_space(4)
        self.runtime.busy = BUSY
        await self.apply(running="wait")
        await self.tick()
        self.assertIsNone(self.storage.job)
        self.runtime.busy = []
        await self.tick()
        self.assertIsNotNone(self.storage.job)
        await self.until(lambda: self.storage.job is None, "the steps end")
        await self.tick()
        self.assertEqual(self.world.commands()[-1], "update-apply v0.3.0")

    async def test_nothing_to_give_back_or_switched_off(self):
        self.assertEqual((await self.call("GET", "/api/update"))["storage"], {"empty_bytes": 0, "first": False})
        self.fill.empty_space(4)
        self.storage.set_auto(False)
        self.assertFalse((await self.call("GET", "/api/update"))["storage"]["first"])
        self.assertEqual((await self.apply())["state"], "starting")
        self.assertEqual(self.world.commands(), ["update-apply v0.3.0"])

    async def test_too_long(self):
        self.holding()
        self.fill.empty_space(4)
        self.storage.seconds["upgrade"] = 0.3
        await self.apply()
        await self.tick()
        await self.until(lambda: self.storage.job is None, "it is ended")
        self.assertEqual(self.storage.results[-1]["outcome"], "time")
        await self.tick()
        self.assertEqual(self.world.commands()[-1], "update-apply v0.3.0")

    async def test_three_minutes_at_most(self):
        self.assertEqual(self.storage.seconds["upgrade"], 180)

    async def test_it_fails(self):
        broken = self.tmp / "broken.py"
        broken.write_text("raise SystemExit(1)")
        self.fill.empty_space(4)
        with mock.patch.object(storagemod, "HELPER", broken):
            await self.apply()
            await self.tick()
            await self.until(lambda: self.storage.job is None, "it is over")
        self.assertEqual(self.storage.results[-1]["outcome"], "failed")
        await self.tick()
        self.assertEqual(self.world.commands()[-1], "update-apply v0.3.0")

    async def test_not_near_the_deadline(self):
        self.fill.empty_space(4)
        self.runtime.busy = BUSY
        await self.apply(running="wait")
        self.runtime.busy = []
        await self.tick(2 * 3600 - 599)
        self.assertEqual(self.world.commands()[-1], "update-apply v0.3.0")
        self.assertIsNone(self.storage.job)

    async def test_cancelling_ends_it(self):
        self.holding()
        self.fill.empty_space(4)
        await self.apply()
        await self.tick()
        await self.until(lambda: self.storage._helper is not None, "it runs")
        await self.call("POST", "/api/update/cancel")
        await self.until(lambda: self.storage.job is None, "it ends")
        self.assertEqual(self.storage.results[-1]["outcome"], "upgrade")
        await self.tick()
        self.assertEqual(self.world.commands(), ["update-wait v0.3.0", "update-cancel"])
        await self.no_hold()

    async def test_root_starts_the_upgrade_meanwhile(self):
        self.holding()
        self.fill.empty_space(4)
        await self.apply()
        await self.tick()
        await self.until(lambda: self.storage._helper is not None, "it runs")
        self.world.at("preflight")
        await self.tick()
        await self.until(lambda: self.storage.job is None, "it ends")
        self.assertEqual(self.world.commands(), ["update-wait v0.3.0"])

    async def test_a_restart_in_between(self):
        self.fill.empty_space(4)
        await self.apply()
        await self.restart()
        self.assertEqual((await self.status())["preparing"], "")
        await self.tick(61)
        self.assertEqual(self.world.commands()[-1], "update-apply v0.3.0")      # without trying again

    async def test_a_manual_run_ends_for_an_upgrade(self):
        self.holding()
        self.fill.empty_space(4)
        await self.call("POST", "/api/storage/compact", expect=202)
        await self.until(lambda: self.storage._helper is not None, "it runs")
        await self.apply()
        await self.until(lambda: self.storage.job is None, "it ends")
        self.assertEqual(self.storage.results[-1]["outcome"], "upgrade")

    async def test_a_clean_up_ends_for_an_upgrade(self):
        ada = self.fill.program("Ada")
        for _ in range(900):
            self.fill.card(ada, 200, 1500)
        plan = await self.call("POST", "/api/storage/preview", {"days": {"details": 90}})
        await self.call("POST", "/api/storage/cleanup", {"plan": plan["plan"]}, expect=202)
        await self.apply()
        await self.until(lambda: self.storage.job is None, "it ends")
        self.assertEqual(self.storage.results[0]["outcome"], "upgrade")


class OlderTests(UpgradeCase):
    converted = False

    async def test_never_a_full_run_before_an_upgrade(self):
        self.fill.empty_space(4)
        note = (await self.call("GET", "/api/update"))["storage"]
        self.assertFalse(note["first"])
        self.assertGreater(note["empty_bytes"], 3 * MB)
        self.assertEqual((await self.apply())["state"], "starting")
        self.assertIsNone(self.storage.job)

    async def test_while_everything_is_copied_an_upgrade_is_refused(self):
        self.holding()
        self.fill.empty_space(4)
        await self.call("POST", "/api/storage/compact", expect=202)
        self.assertEqual(await self.apply(expect=409), storagemod.COPYING)
        self.assertEqual(self.world.commands(), [])


class TidyingTests(UpgradeCase):
    """The write-ahead file is still large."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.db.one("PRAGMA wal_checkpoint(TRUNCATE)")          # making all the tables has written more than the limit below
        patch = mock.patch.object(dbmod, "WAL_LARGE", MB)
        patch.start()
        self.addCleanup(patch.stop)
        self.db.autocheckpoint(0)
        self.db.one("PRAGMA journal_size_limit=%d" % (MB // 2))
        # The Code tab's tables make the write-ahead file bigger at start-up; start these tests from a small one.
        self.db.one("PRAGMA wal_checkpoint(TRUNCATE)")

    async def test_no_upgrade_is_asked_for(self):
        self.fill.empty_space(3)
        self.assertEqual(await self.apply(expect=409), api_update.STILL_TIDYING)
        self.assertEqual(self.world.commands(), [])

    async def test_one_that_waits_goes_on_waiting_and_then_starts(self):
        self.runtime.busy = BUSY
        await self.apply(running="wait")
        self.fill.empty_space(3)
        self.runtime.busy = []
        await self.tick()
        self.assertEqual(((await self.status())["preparing"], self.world.commands()), ("tidying", ["update-wait v0.3.0"]))
        self.storage.look_idle()                                # finishing goes on while an upgrade waits
        await self.until(lambda: self.storage.job is None, "it is small again")
        await self.tick()
        self.assertEqual(self.world.commands()[-1], "update-apply v0.3.0")

    async def test_the_deadline_passes(self):
        self.runtime.busy = BUSY
        await self.apply(running="wait")
        self.fill.empty_space(3)
        self.runtime.busy = []
        await self.tick(2 * 3600)
        await self.tick()
        self.assertEqual((await self.status())["message"], "Cybertron did not get ready in time.")


if __name__ == "__main__":
    unittest.main()
