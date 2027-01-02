"""Use GPU when two things happen at once: turned off while something is under way, an answer that gets lost, a run that is
stopped in the middle. Each test holds one side at the point where it used to go wrong."""

from __future__ import annotations

import asyncio
import contextlib
import time
import unittest
from unittest import mock

import gpu_support as G
import test_runtime_support as S

from cybertron import gpu as gpu_mod
from cybertron.gpu import GpuError, GpuSilent
from cybertron.programd_client import ProgramdError
from cybertron_common import hostgpu

FUSE = {"model": "sim-1b-4bit", "adapter": "a", "name": "merged"}


class RaceCase(G.GpuCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.db = self.ctx.db
        self.row = self.db.one("SELECT * FROM programs")
        await self.turn_on()

    def submit(self, approval="a1-x", **more):
        arguments = hostgpu.host_arguments("gpu_fuse", {**FUSE, **more})
        return self.gpu.submit(self.row, "gpu_fuse", arguments, approval, self.gpu.digest(self.row, "gpu_fuse", arguments), minutes=6)

    def job_row(self):
        return self.db.one("SELECT * FROM gpu_jobs")

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0.01)

    @contextlib.contextmanager
    def held(self, owner, name, when=lambda *args: True):
        """The first call for which ``when`` holds waits until ``go`` is set."""
        real, there, go = getattr(owner, name), asyncio.Event(), asyncio.Event()

        async def wait(*args, **kw):
            if when(*args) and not there.is_set():
                there.set()
                await go.wait()
            return await real(*args, **kw)
        with mock.patch.object(owner, name, wait):
            try:
                yield there, go
            finally:
                go.set()

    def lose_the_answer(self, taken: bool):
        """The connection ends at the next submit, after or before the service took the job."""
        real = self.sim.answer

        def answer(verb, fields, body):
            if verb == "submit":
                self.sim.answer = real
                if taken:
                    real(verb, fields, body)
                raise ConnectionResetError
            return real(verb, fields, body)
        self.sim.answer = answer


class SubmitTests(RaceCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.unit = self.db.x("INSERT INTO team_units(name, manager_id) VALUES('Coding', ?)", (self.row["id"],))
        self.gpu.units.set_hours(self.unit, 5)
        self.sim.step = 5

    def planned(self):
        return round(self.gpu.units.taken(self.unit)[1], 2)

    async def test_the_answer_is_lost_but_the_job_is_there(self):
        self.lose_the_answer(taken=True)
        with self.assertRaisesRegex(GpuSilent, "not known yet"):
            await self.submit(unit=str(self.unit))
        self.assertEqual(self.planned(), 0.1)
        await S.wait_until(lambda: self.job_row()["state"] in ("queued", "running"))
        job = self.sim.jobs[0]["id"]
        self.assertTrue(self.gpu.owns(self.row, job))
        self.assertEqual(self.planned(), 0.1)
        self.assertEqual((await self.actions()).count("gpu.job_started"), 1)

    async def test_the_answer_is_lost_and_so_is_the_job(self):
        self.lose_the_answer(taken=False)
        with self.assertRaises(GpuSilent):
            await self.submit(unit=str(self.unit))
        await self.gpu.tick()
        self.assertEqual((self.job_row()["state"], self.planned()), (gpu_mod.UNCLEAR, 0.1))      # it may still turn up
        with mock.patch.object(gpu_mod, "UNCLEAR_SECONDS", 0):
            await S.wait_until(lambda: self.job_row() is None)
        self.assertEqual(self.planned(), 0)

    async def test_a_no_of_the_service_costs_nothing(self):
        with mock.patch.object(self.sim, "_submit", side_effect=gpu_mod.HostGpuError("Too many jobs are waiting.")):
            with self.assertRaisesRegex(GpuError, "Too many jobs"):
                await self.submit(unit=str(self.unit))
        self.assertEqual((self.job_row(), self.planned()), (None, 0))

    async def test_a_run_that_is_stopped_while_the_job_is_on_its_way(self):
        async with self.gpu.link._lock:
            task = asyncio.ensure_future(self.submit())
            await self.settle()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await S.wait_until(lambda: self.sim.jobs and self.job_row()["job"] == self.sim.jobs[0]["id"])
        self.assertTrue(self.gpu.owns(self.row, self.sim.jobs[0]["id"]))

    async def test_what_waits_behind_the_end_is_not_sent(self):
        for end in (self.gpu.kill, self.gpu.turn_off, lambda: self.gpu.turn_off(jobs=True), lambda: self.gpu.cut("sudo")):
            async with self.gpu.link._lock:
                task = asyncio.ensure_future(self.submit(unit=str(self.unit)))
                await self.settle()
                ending = asyncio.ensure_future(end())
                await self.settle()
            with self.assertRaises(GpuError):
                await task
            await ending
            self.assertEqual((self.asked_host("submit"), self.job_row(), self.planned()), ([], None, 0))
            if self.sim.key is None:
                self.sim.step = 0.02
                await self.turn_on()
                self.sim.step = 5

    async def test_an_end_that_is_already_over_counts_too(self):
        """Everything was ended and told while this one waited, and nothing else stands in the way any more."""
        async with self.gpu.link._lock:
            task = asyncio.ensure_future(self.submit())
            await self.settle()
            with mock.patch.object(self.gpu, "cancel_all", mock.AsyncMock()):
                await self.gpu.kill()
            self.gpu.require()
        with self.assertRaisesRegex(GpuError, "stopped in the meantime"):
            await task
        self.assertEqual(self.asked_host("submit"), [])

    async def test_the_same_connection_for_two(self):
        answers = await asyncio.gather(self.submit("a1-x"), self.submit("a2-x", name="other"), self.gpu.ask("state"), self.gpu.workspace(self.row))
        self.assertEqual([answers[0]["approval"], answers[1]["approval"]], ["a1-x", "a2-x"])
        self.assertIn("handshake", answers[2][0])
        self.assertIn("models", answers[3])


class SwitchTests(RaceCase):
    async def test_off_while_it_is_being_turned_on(self):
        await self.gpu.turn_off()
        digest = (await self.document())["offer_digest"]
        with self.held(self.gpu, "_leave", lambda verb, *_: verb == "on") as (there, go):
            on = asyncio.ensure_future(self.gpu.turn_on(digest))
            await there.wait()
            off = asyncio.ensure_future(self.gpu.turn_off())
            await self.settle()
            go.set()
            with self.assertRaisesRegex(GpuError, "turned off in the meantime"):
                await on
            await off
        await asyncio.sleep(0.3)
        await self.state_is("off")                  # a busy machine may still be stopping the setup
        self.assertEqual((self.sim.key, self.db.get_setting("gpu_was_on")), (None, None))

    async def test_on_right_after_off(self):
        """The computer needs a moment to take the "off" and to publish a new nonce. The old one would be refused."""
        real = self.sim.take

        async def slow(line):
            if line.startswith("off "):
                await asyncio.sleep(0.5)
            await real(line)
        with mock.patch.object(self.sim, "take", slow):
            await self.gpu.turn_off()
            await self.gpu.turn_on(self.gpu.seen.offer_digest)
            await self.state_is("on")
        self.assertNotIn("gpu.setup_failed", await self.actions())

    async def test_off_while_on_waits_for_the_computer(self):
        self.sim.helper = False
        await self.gpu.turn_off()
        on = asyncio.ensure_future(self.gpu.turn_on(self.gpu.seen.offer_digest))
        await asyncio.sleep(0.3)
        self.assertFalse(on.done())
        begun = time.monotonic()
        await self.gpu.turn_off()
        self.assertLess(time.monotonic() - begun, 3)
        with self.assertRaisesRegex(GpuError, "turned off in the meantime"):
            await on

    async def test_off_while_it_comes_back_by_itself(self):
        await self.gpu.turn_off()
        with self.held(self.gpu, "_leave", lambda verb, *_: verb == "on") as (there, go):
            self.db.set_setting("gpu_was_on", "1")
            self.gpu._resumed = False
            await asyncio.wait_for(there.wait(), 5)
            off = asyncio.ensure_future(self.gpu.turn_off())
            await self.settle()
            go.set()
            await off
        await asyncio.sleep(0.3)
        await self.state_is("off")                  # a busy machine may still be stopping the setup
        self.assertEqual((self.sim.key, self.db.get_setting("gpu_was_on")), (None, None))

    async def test_on_again_while_the_end_is_not_over(self):
        digest = self.gpu.seen.offer_digest
        with self.held(self.ctx.gridctl, "run", lambda *args: args[:2] == ("gpu-link", "off")) as (there, go):
            off = asyncio.ensure_future(self.gpu.turn_off())
            await there.wait()
            on = asyncio.ensure_future(self.gpu.turn_on(digest))
            await asyncio.sleep(0.2)
            self.assertFalse(on.done())
            go.set()
            await asyncio.gather(off, on)
        await self.state_is("on")
        await asyncio.sleep(0.2)
        self.assertEqual((self.gpu.state()[0], self.db.get_setting("gpu_was_on")), ("on", "1"))

    async def test_a_slow_look_does_not_bring_back_what_was(self):
        real, first = gpu_mod.read_folder, [True]

        def slow(folder):
            seen = real(folder)
            if first and first.pop():
                time.sleep(0.3)
            return seen
        with mock.patch.object(gpu_mod, "read_folder", slow):
            old = asyncio.ensure_future(self.gpu.look())
            await asyncio.sleep(0.1)
            self.sim.cut()
            await asyncio.gather(old, self.gpu.look())
        self.assertIsNone(self.gpu.seen.key)

    async def test_a_connection_made_during_the_end(self):
        link, real = gpu_mod.Link(self.sim.folder), gpu_mod.socket_in_order

        def slow(folder):
            time.sleep(0.2)
            return real(folder)
        with mock.patch.object(gpu_mod, "socket_in_order", slow):
            asking = asyncio.ensure_future(link.ask(self.sim.key, "state"))
            await asyncio.sleep(0.05)
            link.close()
            with self.assertRaises(GpuSilent):
                await asking
        self.assertIsNone(link._open)

    async def test_the_block_for_sudo_stays_while_it_ends(self):
        self.gpu._task.cancel()
        self.gpu._cutting, self.gpu.sudo_block, self.gpu._key_known = 1, True, b""
        await self.gpu._ask_state()
        self.assertTrue(self.gpu.sudo_block)
        self.gpu._cutting = 0


class ToolTests(RaceCase):
    async def test_off_while_the_question_is_prepared(self):
        """Before, this was an error that no text explained."""
        real = self.gpu.workspace

        async def workspace(program):
            works = await real(program)
            await self.gpu.turn_off()
            return works
        with mock.patch.object(self.gpu, "workspace", workspace), self.assertRaisesRegex(GpuError, "is off"):
            await self.gpu.tools.prepare(self.row, "gpu_dataset_upload", {"path": "data.jsonl", "name": "mine"})

    async def test_off_right_before_the_question(self):
        real = self.gpu.tools.prepare

        async def prepare(*args):
            ask = await real(*args)
            await self.gpu.turn_off()
            return ask
        with mock.patch.object(self.gpu.tools, "prepare", prepare):
            card = await self.run_tool("gpu_dataset_upload", {"path": "data.jsonl", "name": "mine"}, decision=None)
        self.assertEqual((card["status"], self.db.q("SELECT * FROM approvals WHERE status='pending'")), ("error", []), card)
        self.assertIn("is off", card["result"])
        self.assertEqual(list(self.gpu.tools.spool.iterdir()), [])

    def lock_after_one(self, verb):
        real = self.sim.answer

        def answer(asked, fields, body):
            if asked == verb:
                self.gpu.locked = True
            return real(asked, fields, body)
        self.sim.answer = answer

    async def test_an_upload_ends_between_two_pieces(self):
        self.ctx.programd.backend.put("scout", self.home + "big.jsonl", b'{"text": "%s"}\n' % (b"x" * 1000) * 2500)
        self.lock_after_one("put_dataset")
        with mock.patch.object(self.gpu, "tick", mock.AsyncMock()):        # or that ends the connection first
            card = await self.run_tool("gpu_dataset_upload", {"path": "big.jsonl", "name": "big"})
        self.assertEqual((card["status"], card["result"]), ("error", "Use GPU is locked on this computer."))
        self.assertEqual(len(self.asked_host("put_dataset")), 1)

    async def test_a_copy_of_a_result_ends_between_two_pieces(self):
        """The program hears the real reason, and keeps the file it had."""
        big = b"y" * (2 * hostgpu.CHUNK + 5)
        self.sim.results["scout"] = [{"id": "res", "kind": "gguf", "model": "m", "files": [{"name": "f.bin", "bytes": len(big)}]}]
        self.sim.files["scout/res/f.bin"] = big
        files = self.ctx.programd.backend.files["scout"]
        files[self.home + "out.bin"] = (b"older", 0)
        self.lock_after_one("get_artifact")
        with mock.patch.object(self.gpu, "tick", mock.AsyncMock()):        # or that ends the connection first
            card = await self.run_tool("gpu_artifact_fetch", {"artifact": "res", "file": "f.bin", "path": "out.bin"})
        self.assertEqual((card["status"], card["result"]), ("error", "Use GPU is locked on this computer."))
        self.assertEqual((len(self.asked_host("get_artifact")), files[self.home + "out.bin"][0]), (1, b"older"))

    async def test_the_reason_is_not_lost_on_the_way_to_the_program(self):
        async def write_file(slug, path, pieces):       # as over the real connection, which only says that it broke
            try:
                async for _ in pieces:
                    pass
            except GpuError:
                raise ProgramdError(503, "not reachable") from None
        ask = mock.Mock(args={"path": "x", "artifact": "a", "file": "f"}, digest="0" * 64, size=5)
        with mock.patch.object(self.ctx.programd, "write_file", write_file), self.assertRaisesRegex(GpuError, "no such file"):
            await self.gpu.tools._fetch(self.row, ask, "a1-x")

    async def test_a_reader_that_still_runs_when_the_copy_ends(self):
        """Closing the pieces while they are being read is an error of Python; it must not hide what went wrong."""
        reading = []

        async def write_file(slug, path, pieces):
            reading.append(asyncio.ensure_future(anext(pieces)))
            await self.settle()
            raise ProgramdError(502, "gone")
        ask = mock.Mock(args={"path": "x", "artifact": "a", "file": "f"}, digest="0" * 64, size=5)
        async with self.gpu.link._lock:
            with mock.patch.object(self.ctx.programd, "write_file", write_file), self.assertRaisesRegex(GpuError, "could not be written"):
                await self.gpu.tools._fetch(self.row, ask, "a1-x")
            reading[0].cancel()
            await asyncio.gather(*reading, return_exceptions=True)

    async def test_no_copy_of_a_dataset_is_left_behind(self):
        @contextlib.asynccontextmanager
        async def never(slug, path):
            await asyncio.Event().wait()
            yield
        with mock.patch.object(self.ctx.programd, "open_file", never):
            task = asyncio.ensure_future(self.gpu.tools.prepare(self.row, "gpu_dataset_upload", {"path": "data.jsonl", "name": "mine"}))
            await S.wait_until(lambda: self.gpu.tools.spool.exists() and list(self.gpu.tools.spool.iterdir()))
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.gpu.tools.discard(self.row["id"])
        await asyncio.sleep(0.05)
        self.assertEqual(list(self.gpu.tools.spool.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
