"""The size limit for stored tool details (SPEC 4.6, "Storage")."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from cybertron import storage_limit
from cybertron.runtime import Runtime
from storage_support import StorageCase


class LimitCase(StorageCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ada = self.fill.program("Ada")
        self.limit = self.storage.limit
        self.limit.unit = 1000                  # 100 "MB" are 100 kB
        patch = mock.patch.object(storage_limit, "NEWEST_CARDS", 5)
        patch.start()
        self.addCleanup(patch.stop)

    def cards(self, program=None):
        rows = self.db.q("SELECT id, tool FROM messages WHERE program_id=? AND kind='tool_call' ORDER BY id", (program or self.ada,))
        return [(row["id"], "trimmed" in json.loads(row["tool"])) for row in rows]

    def short(self, program=None):
        return [short for _, short in self.cards(program)]

    def total(self):
        return self.db.one("SELECT SUM(LENGTH(CAST(tool AS BLOB))) AS n FROM messages WHERE program_id=?", (self.ada,))["n"]

    async def settled(self):
        while self.limit._sums:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0)

    async def step(self, size=3000, run=7, **more):
        """As the runtime does after a tool step."""
        mid = self.fill.card(self.ada, 0, size, run=run, **more)
        self.limit.step_done(self.ada, run, mid)
        await self.settled()
        return mid

    async def switch_on(self, megabytes=100):
        plan = await self.call("POST", "/api/storage/preview", {"limit_mb": megabytes})
        await self.call("POST", "/api/storage/limit", {"plan": plan["plan"]}, expect=202)
        await self.job_done()
        return plan


class SwitchTests(LimitCase):
    async def test_off_until_it_is_switched_on(self):
        shown = (await self.call("GET", "/api/storage"))["settings"]
        self.assertEqual((shown["limit"], shown["limit_mb"]), (False, 100))
        for _ in range(60):
            await self.step()
        self.assertNotIn(True, self.short())

    async def test_switching_it_on_shortens_the_oldest_first(self):
        for _ in range(50):
            self.fill.card(self.ada, 1)
        whole = self.total()
        plan = await self.switch_on()
        count = plan["totals"]["details"]["count"]
        self.assertEqual(self.short(), [True] * count + [False] * (50 - count))
        self.assertLessEqual(self.total(), 90_000)
        self.assertGreater(self.total(), 85_000)                    # and no more than necessary
        self.assertEqual(whole - self.total(), plan["bytes"])
        self.assertEqual(self.audit("storage.limit"), [("storage.limit", {"on": True, "mb": 100})])
        shown = (await self.call("GET", "/api/storage"))
        self.assertEqual((shown["settings"]["limit"], shown["results"][0]["kind"], shown["results"][0]["outcome"]), (True, "limit", "done"))
        card = json.loads(self.db.one("SELECT tool FROM messages ORDER BY id")["tool"])
        self.assertEqual(card["trimmed"]["why"], "limit")

    async def test_nothing_is_stored_before_the_confirmation(self):
        await self.call("POST", "/api/storage/preview", {"limit_mb": 50})
        self.assertEqual((self.limit.on, self.limit.megabytes, self.db.get_setting("storage_tool_limit")), (False, 100, None))

    async def test_changing_and_switching_off(self):
        await self.switch_on()
        await self.call("PUT", "/api/storage/settings", {"limit_mb": 50}, expect=409)
        self.assertEqual((await self.call("PUT", "/api/storage/settings", {"limit_mb": 250}))["settings"]["limit_mb"], 250)
        await self.switch_on(50)
        self.assertEqual(self.limit.megabytes, 50)
        self.assertFalse((await self.call("PUT", "/api/storage/settings", {"limit": False}))["settings"]["limit"])
        await self.stop()
        await self.boot()
        self.assertEqual((self.storage.limit.on, self.storage.limit.megabytes), (False, 50))

    async def test_a_damaged_setting(self):
        self.db.set_setting("storage_tool_limit_mb", "a lot")
        await self.stop()
        await self.boot()
        self.assertEqual(self.storage.limit.megabytes, 100)


class StepTests(LimitCase):
    async def test_it_stays_below_the_limit(self):
        await self.switch_on()
        for number in range(120):
            await self.step(run=number)
            self.assertLess(self.total(), 112_000)
        short = self.short()
        count = short.count(True)
        self.assertGreater(count, 50)
        self.assertEqual(short, [True] * count + [False] * (120 - count))

    async def test_the_newest_and_those_of_this_run_stay(self):
        await self.switch_on()
        old = [self.fill.card(self.ada, 1, 1000, run=1) for _ in range(3)]
        for _ in range(8):
            await self.step(40_000, run=2)
        cards = dict(self.cards())
        self.assertEqual([cards[i] for i in old], [True] * 3)
        self.assertEqual(list(cards.values())[3:], [False] * 8)
        self.assertGreater(self.total(), 300_000)                   # above the limit, and nothing breaks
        for _ in range(30):
            await self.step(1100, run=3)
        self.assertEqual(self.short()[3:10], [True] * 7)            # the next run may, until it is below 90 %
        self.assertLess(self.total(), 90_000)

    async def test_a_stored_secret_is_not_cut_in_two(self):
        """In a card that the scrubber has not got to yet. While the secrets are locked nobody can tell where one is."""
        await self.ctx.secrets.close()
        secret = "".join("%02x" % (n * 37 % 256) for n in range(20))
        self.db.x("INSERT INTO resources(program_id, name, kind, env) VALUES(?, 'shop', 'api', ?)",
                  (self.ada, self.db.vault.seal_env({"SHOP_KEY": secret})))
        await self.switch_on()
        first = self.fill.card(self.ada, 1, run=1, result="x" * 180 + " " + secret + "y" * 3000)
        with mock.patch.object(self.db.vault, "state", "locked"):
            for _ in range(60):
                await self.step(run=2)
            self.assertNotIn(True, self.short())
        for _ in range(5):
            await self.step(run=3)
        text = self.db.one("SELECT tool FROM messages WHERE id=?", (first,))["tool"]
        self.assertIn("trimmed", json.loads(text))
        self.assertNotIn(secret[:8], text)
        self.assertIn("[secret", text)

    async def test_the_sum_survives_a_step_while_it_is_made(self):
        await self.switch_on()
        first = self.fill.card(self.ada, 0, 10_000)
        self.limit.step_done(self.ada, 1, first)
        second = self.fill.card(self.ada, 0, 20_000)
        self.limit.step_done(self.ada, 1, second)
        await self.settled()
        self.assertEqual(self.limit._totals[self.ada].bytes, self.total())

    async def test_a_reset_while_the_sum_is_made(self):
        await self.switch_on()
        self.limit.step_done(self.ada, 1, self.fill.card(self.ada, 0, 10_000))
        self.db.x("DELETE FROM messages")
        self.limit.forget(self.ada)
        await self.settled()
        self.assertEqual(self.limit._totals, {})
        await self.step(500)
        self.assertEqual(self.limit._totals[self.ada].bytes, self.total())

    async def test_a_wrong_sum_costs_nothing(self):
        await self.switch_on()
        await self.step()
        self.limit._totals[self.ada].bytes = 10**9
        for _ in range(3):
            await self.step()
        self.assertNotIn(True, self.short())

    async def test_an_error_does_not_reach_the_program(self):
        await self.switch_on()
        with mock.patch.object(self.db, "one", side_effect=RuntimeError("broken")), self.assertLogs("cybertron.storage", "ERROR"):
            self.limit.step_done(self.ada, 1, 1)

    async def test_not_while_something_else_works_on_the_data(self):
        await self.switch_on(50)
        for number in range(12):
            await self.step(run=number)
        with mock.patch.object(self.storage, "maintenance", lambda: "copying"):
            for _ in range(10):
                await self.step(run=2)
        self.assertNotIn(True, self.short())
        await self.step(run=3)
        await self.step(run=3)
        self.assertIn(True, self.short())


class RuntimeTests(LimitCase):
    runtime = Runtime

    async def test_a_real_tool_step_asks_for_it(self):
        from test_runtime_support import StubLLM, add_provider, tool_call
        stub = await StubLLM().start()
        self.addAsyncCleanup(stub.close)
        provider = add_provider(self.db, stub.base_url)
        await self.call("POST", "/api/programs", {"name": "Cleo", "provider_id": provider}, expect=201)
        program = self.db.one("SELECT id FROM programs WHERE slug='cleo'")["id"]
        await self.switch_on()
        seen = []
        await self.until(lambda: not self.ctx.runtime.busy_programs(), "the program is idle")
        stub.script[:] = [{"tool_calls": [tool_call("brain_read", {"path": "MEMORY.md"})]}]
        with mock.patch.object(self.limit, "step_done", lambda *args: seen.append(args)):
            await self.call("POST", "/api/programs/%d/messages" % program, {"text": "go"})
            await self.until(lambda: seen, "the step is done")
            await self.until(lambda: not self.ctx.runtime.busy_programs(), "the run is over")
        row = self.db.one("SELECT id, run_id, kind FROM messages WHERE id=?", (seen[0][2],))
        self.assertEqual((seen[0][0], seen[0][1], row["kind"]), (program, row["run_id"], "tool_call"))
        self.limit._totals[program] = storage_limit._Total()
        await self.call("POST", "/api/programs/%d/reset" % program)
        self.assertNotIn(program, self.limit._totals)


if __name__ == "__main__":
    unittest.main()
