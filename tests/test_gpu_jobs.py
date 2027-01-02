"""The connection to the service, its jobs, and everything that ends them."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import time
import traceback
import unittest
from unittest import mock

import gpu_support as G
import test_runtime_support as S

from cybertron import gpu as gpu_mod
from cybertron.gpu import GpuError, GpuSilent, clean_job
from cybertron_common import hostgpu
from cybertron_hostgpu.conformance import CREATED, PROGRAM
from hostgpu_support import LORA, Rig


class JobCase(G.GpuCase):
    async def running_job(self):
        await self.with_dataset()
        self.sim.step = 0.1
        await self.run_tool("gpu_lora_train", {**G.TRAIN, "iters": 5000})
        await S.wait_until(lambda: self.sim.jobs[0]["state"] == "running" and self.gpu.state()[0] == "running")
        return self.sim.jobs[0]

    def went_away(self, why):
        self.sim.cut()
        self.sim.ended = why
        self.sim.beat()


class KillTests(JobCase):
    async def test_the_kill_switch_ends_jobs(self):
        job = await self.running_job()
        await self.call("POST", "/api/kill", {"on": True})
        self.assertEqual(job["state"], "cancelled")
        self.assertIsNone(self.ctx.db.get_setting("gpu_cancel_owed"))
        self.assertIn("gpu.kill", await self.actions())
        answer = await self.call("POST", "/api/gpu/resume", {}, expect=409)
        self.assertIn("kill switch", answer["error"])
        await self.call("POST", "/api/kill", {"on": False})
        await asyncio.sleep(0.3)
        self.assertEqual([one["state"] for one in self.sim.jobs], ["cancelled"])        # nothing starts again

    async def test_when_the_service_does_not_answer(self):
        """The switch itself works and does not wait for long; the rest is done at the next contact."""
        job = await self.running_job()
        self.sim.step = 60                                  # it would not end by itself
        self.sim.deaf = True
        with self.subTest("the switch"):
            begun = time.monotonic()
            await self.call("POST", "/api/kill", {"on": True})
            self.assertLess(time.monotonic() - begun, 11)
        self.assertEqual((job["state"], self.ctx.db.get_setting("gpu_cancel_owed")), ("running", '[""]'))
        await self.call("POST", "/api/kill", {"on": False})
        with self.assertRaisesRegex(GpuError, "still being ended"):
            self.gpu.require()                              # not before the service has heard of it
        self.sim.deaf = False
        await S.wait_until(lambda: job["state"] == "cancelled", 30)
        await S.wait_until(lambda: self.ctx.db.get_setting("gpu_cancel_owed") is None)

    async def test_when_it_throws(self):
        await self.running_job()
        with mock.patch.object(self.gpu.link, "ask", side_effect=RuntimeError("broken")):
            await self.call("POST", "/api/kill", {"on": True})
            self.assertTrue((await self.call("GET", "/api/state"))["kill"])
            self.assertEqual(self.ctx.db.get_setting("gpu_cancel_owed"), '[""]')
        await S.wait_until(lambda: self.sim.jobs[0]["state"] == "cancelled")

    async def test_what_is_owed_after_a_restart(self):
        job = await self.running_job()
        self.ctx.db.set_setting("gpu_cancel_owed", '[""]')         # as an earlier server has left it
        await S.wait_until(lambda: job["state"] == "cancelled")

    async def test_a_deleted_program(self):
        job = await self.running_job()
        await self.call("DELETE", self.url)
        self.assertEqual(job["state"], "cancelled")
        self.assertEqual(self.asked_host("cancel_all")[-1]["program"], "scout")


class SwitchTests(JobCase):
    async def test_pause_and_resume(self):
        job = await self.running_job()
        self.assertEqual((await self.call("POST", "/api/gpu/pause", {}))["state"], "paused")
        self.assertEqual(job["state"], "paused")
        self.assertIn((await self.call("POST", "/api/gpu/resume", {}))["state"], ("on", "running"))
        await S.wait_until(lambda: job["state"] == "running")

    async def test_off_and_stop_end_the_jobs(self):
        job = await self.running_job()
        document = await self.call("POST", "/api/gpu/off", {})
        self.assertEqual((document["state"], document["was_on"], job["state"]), ("off", False, "cancelled"))
        await self.turn_on()
        self.assertEqual(job["state"], "cancelled")             # and it does not go on
        document = await self.call("POST", "/api/gpu/stop", {})
        self.assertEqual((document["state"], job["state"]), ("off", "cancelled"))

    async def test_off_without_an_answer(self):
        await self.running_job()
        self.sim.deaf = True
        with mock.patch.object(gpu_mod, "OFF_SECONDS", 0.2):
            document = await self.call("POST", "/api/gpu/off", {})
        self.assertEqual(document["state"], "off")
        self.assertIsNone(self.sim.key)

    async def test_silence_for_a_long_time(self):
        await self.turn_on()
        self.sim.deaf = True
        with mock.patch.object(gpu_mod, "ANSWER_SECONDS", 0.1), mock.patch.object(gpu_mod, "SILENT_SECONDS", 0.3), \
                mock.patch.object(gpu_mod, "LINKED_SECONDS", 0.2):
            self.gpu.link.ask.__func__.__kwdefaults__["timeout"] = 0.1
            try:
                await S.wait_until(lambda: self.sim.key is None)
            finally:
                self.gpu.link.ask.__func__.__kwdefaults__["timeout"] = gpu_mod.ANSWER_SECONDS
        self.assertIn("gpu.mode_off", await self.actions())
        self.assertEqual(self.ctx.db.get_setting("gpu_was_on"), "1")       # the owner has not turned it off

    async def test_a_lock_that_comes_later(self):
        await self.turn_on()
        self.grid.locks["gpu"] = True
        self.gpu._facts_at = -1e9
        await S.wait_until(lambda: self.sim.key is None)
        document = await self.document()
        self.assertEqual((document["state"], document["locked"], document["can_switch"]), ("off", True, False))
        answer = await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": document["offer_digest"]}, expect=403)
        self.assertEqual(answer["code"], "locked")

    async def test_a_job_that_the_service_does_not_know(self):
        await self.running_job()
        self.sim.jobs.clear()
        await S.wait_until(lambda: self.ctx.db.one("SELECT state FROM gpu_jobs")["state"] == "lost")
        self.assertIn("gpu.job_finished", await self.actions())

    async def test_cancel_from_the_page(self):
        job = await self.running_job()
        document = await self.call("POST", "/api/gpu/jobs/scout/%s/cancel" % job["id"], {})
        self.assertEqual((document["jobs"][0]["state"], document["jobs"][0]["program_name"]), ("cancelled", "Scout"))
        await self.call("POST", "/api/gpu/jobs/scout/unknown/cancel", {}, expect=409)
        await self.call("POST", "/api/gpu/jobs/scout/A%20B/cancel", {}, expect=404)


class AfterStartTests(JobCase):
    """Once after a start of the server, the wish of the owner is carried out again."""

    def restarted(self, version="v-before", installed=True):
        self.gpu._resumed = self.gpu._update_asked = False
        self.ctx.db.set_setting("gpu_was_on", "1")
        self.ctx.db.set_setting("gpu_was_version", version)
        self.sim.offer["installed"] = installed
        self.sim.publish()

    async def test_it_comes_back_after_an_upgrade(self):
        self.restarted()
        await self.state_is("on")
        entry = next(entry for entry in await self.audit() if entry["action"] == "gpu.on_requested")
        self.assertIn("again after the upgrade", entry["detail"])
        self.assertEqual(entry["actor"], "system")
        log = await self.call("GET", "/api/gpu/log")
        self.assertIn("Turning on Use GPU was asked for, again after the upgrade", [one["text"] for one in log["entries"]])

    async def test_only_once(self):
        self.restarted()
        await self.state_is("on")
        await self.sim.take("off 0123456789abcdef")                # this computer has turned it off
        await self.state_is("off")
        await asyncio.sleep(0.3)
        self.assertEqual(self.gpu.state()[0], "off")

    async def test_turned_off_at_the_computer_itself(self):
        await self.turn_on()
        self.went_away("owner")
        await S.wait_until(lambda: self.ctx.db.get_setting("gpu_was_on") is None)
        self.gpu._resumed = False                                   # also not after a restart of the server
        await asyncio.sleep(0.3)
        document = await self.document()
        self.assertEqual((document["state"], document["was_on"], document["comes_back"]), ("off", False, False))

    async def test_it_comes_back_when_it_ended_by_itself_but_not_for_ever(self):
        await self.turn_on()
        for _ in range(gpu_mod.AGAIN_PER_HOUR):
            session = self.sim.key
            await S.wait_until(lambda: not self.gpu._setting_up())
            self.went_away("failed")
            await S.wait_until(lambda: self.sim.key not in (None, session) and self.gpu.linked, 10)
        await S.wait_until(lambda: not self.gpu._setting_up())
        with mock.patch.object(self.gpu, "_after_start", mock.AsyncMock()):
            self.went_away("failed")
            self.assertTrue((await self.document())["comes_back"])
        await S.wait_until(lambda: self.gpu._gave_up)
        document = await self.document()
        self.assertEqual((document["state"], document["comes_back"], document["was_on"], document["can_switch"]), ("off", False, True, True))
        self.assertIn("several times", document["reason"])
        self.assertEqual((await self.actions()).count("gpu.gave_up"), 1)
        self.assertEqual((await self.turn_on())["reason"], "")       # the owner can, and then it counts from the beginning

    async def test_not_when_something_is_in_the_way(self):
        for change in ("sudo", "kill", "install", "wish", "old"):
            with self.subTest(change):
                self.restarted(installed=change != "install")       # at once: a look can come at any moment
                if change == "sudo":
                    self.grid.programs["scout"]["sudo"] = True
                elif change == "kill":
                    await self.call("POST", "/api/kill", {"on": True})
                elif change == "wish":
                    self.ctx.db.set_setting("gpu_was_on", None)
                else:
                    self.gpu._started = time.time() + 60            # nothing was heard since the start
                await asyncio.sleep(0.3)
                self.assertEqual((self.sim.key, [one for one in await self.actions() if one == "gpu.on_requested"]), (None, []))
                self.grid.programs["scout"]["sudo"] = False
                self.gpu._resumed = self.gpu._update_asked = True
                if change == "kill":
                    await self.call("POST", "/api/kill", {"on": False})

    async def test_the_files_that_came_with_the_upgrade(self):
        files = self.tmp / "files.json"
        files.write_text("{}")
        with mock.patch.object(gpu_mod, "HOST_FILES", files), mock.patch.object(self.sim, "take", wraps=self.sim.take) as take:
            self.restarted()
            self.assertTrue((await self.document())["host_update"])
            await self.state_is("on")
        lines = [call.args[0].split() for call in take.call_args_list]
        self.assertEqual([line[0] for line in lines], ["host-update", "on"])
        self.assertEqual(lines[0][3], hostgpu.sha256(b"{}"))

    @contextlib.contextmanager
    def new_files(self):
        files = self.tmp / "files.json"
        files.write_text("{}")
        with mock.patch.object(gpu_mod, "HOST_FILES", files), mock.patch.object(self.sim, "take", wraps=self.sim.take) as take:
            self.asked = lambda: [call.args[0].split()[0] for call in take.call_args_list].count("host-update")
            yield

    async def test_the_files_also_when_it_stayed_on_but_not_during_a_job(self):
        job = await self.running_job()
        with self.new_files():
            self.restarted()
            await asyncio.sleep(0.5)
            self.assertEqual(self.asked(), 0)
            await self.call("POST", "/api/gpu/jobs/scout/%s/cancel" % job["id"], {})
            await S.wait_until(lambda: self.asked() == 1)
            await asyncio.sleep(0.5)
            self.assertEqual(self.asked(), 1)

    async def test_no_older_files_after_a_rollback(self):
        self.sim.offer["host_version"] = "99.0.0"
        self.sim.publish()
        await S.wait_until(lambda: self.gpu.seen.offer and self.gpu.seen.offer["host_version"] == "99.0.0")
        with self.new_files():
            self.restarted()
            await self.state_is("on")
            self.assertFalse((await self.document())["host_update"])
            self.assertEqual(self.asked(), 0)

    async def test_the_files_wait_until_the_computer_takes_them(self):
        verbs = self.sim.offer["verbs"]
        self.sim.offer["verbs"] = [verb for verb in verbs if verb != "host-update"]      # locked there
        self.sim.publish()
        await S.wait_until(lambda: self.gpu.seen.offer and "host-update" not in self.gpu.seen.offer["verbs"])
        with self.new_files():
            self.restarted()
            await self.state_is("on")
            self.assertEqual(self.asked(), 0)
            self.sim.offer["verbs"] = verbs
            self.sim.publish()
            await S.wait_until(lambda: self.asked() == 1)


class MaintenanceTests(JobCase):
    """While the data file is copied nothing is written, and the service still hears from the server."""

    @contextlib.contextmanager
    def copying(self):
        writes, db = [], self.ctx.db
        self.ctx.audit.hold()
        db.before_write = lambda: writes.append("".join(traceback.format_stack()[-6:-2]))
        try:
            with mock.patch.object(self.ctx.storage, "_copying", True):
                yield writes
        finally:
            db.before_write = None
            self.ctx.audit.release()

    async def test_nothing_is_written(self):
        job = await self.running_job()
        with self.copying() as writes:
            asked = len(self.asked_host("state"))
            self.sim._finish(job)
            self.assertEqual((await self.call("POST", "/api/gpu/pause", {}))["state"], "paused")
            await S.wait_until(lambda: len(self.asked_host("state")) > asked + 3)
            self.sim.session = "s-another"
            await asyncio.sleep(0.2)
            self.assertEqual(writes, [])
            self.assertEqual(self.ctx.db.one("SELECT state FROM gpu_jobs")["state"], "running")
        await S.wait_until(lambda: self.ctx.db.one("SELECT state FROM gpu_jobs")["state"] == "done")
        await S.wait_until(lambda: self.ctx.db.get_setting("gpu_session") == "s-another")

    async def test_it_goes_away_and_comes_back_afterwards(self):
        await self.turn_on()
        await S.wait_until(lambda: not self.gpu._setting_up())
        with self.copying() as writes:
            self.went_away("failed")
            await asyncio.sleep(0.3)
            self.assertEqual((writes, self.sim.key, self.gpu.state()[0]), ([], None, "off"))
        await self.state_is("on")

    async def test_off_works(self):
        await self.running_job()
        with self.copying():
            self.assertEqual((await self.call("POST", "/api/gpu/off", {}))["state"], "off")
        self.assertEqual((self.sim.key, self.sim.jobs[0]["state"], self.ctx.db.get_setting("gpu_was_on")), (None, "cancelled", None))


class LinkTests(G.GpuCase):
    async def test_the_wrong_key(self):
        await self.turn_on()
        with self.assertRaises(GpuSilent):
            await self.gpu.link.ask(b"x" * 32, "state")
        await self.gpu.link.ask(self.sim.key, "state")              # and the next one works again

    async def test_an_answer_that_was_changed(self):
        await self.turn_on()
        seal = hostgpu.Seal.seal
        with mock.patch.object(hostgpu.Seal, "seal", lambda this, c, b=b"": seal(this, c, b).replace(b"mac-mlx", b"mac-mlY")):
            with self.assertRaises(GpuSilent):
                await self.gpu.link.ask(self.sim.key, "state")

    async def test_a_late_answer_is_not_taken_for_the_next(self):
        await self.turn_on()
        self.sim.deaf = True
        with self.assertRaises(GpuSilent):
            await self.gpu.link.ask(self.sim.key, "state", timeout=0.1)
        self.assertIsNone(self.gpu.link._open)

    async def test_a_handshake_with_something_private(self):
        await self.turn_on()
        with mock.patch.object(self.sim, "handshake", return_value=dict(self.sim.handshake(), reason="see /Users/somebody/x", state="off")):
            await S.wait_until(lambda: self.gpu.shake is None)
            document = await self.document()
        self.assertEqual(document["state"], "unavailable")
        self.assertNotIn("somebody", json.dumps(document))

    async def test_an_event_when_something_changes(self):
        seen = []
        await self.gpu.tick()
        await self.gpu.facts(fresh=True)
        with mock.patch.object(self.ctx.events, "publish", side_effect=lambda name, data=None: seen.append((name, data))):
            self.gpu._tell()
            seen.clear()
            self.sim.beat()
            await self.gpu.tick()
            self.assertEqual(seen, [])
            self.gpu.locked = True
            self.gpu._tell()
            self.assertEqual(seen, [("gpu.updated", {})])

    def test_jobs_are_taken_apart(self):
        good = {"id": "j-1", "tool": "gpu_fuse", "state": "done"}
        self.assertEqual(clean_job(good)["metrics"], {})
        for bad in (None, [], {}, {**good, "id": "../x"}, {**good, "tool": "shell_exec"}, {**good, "state": "strange"}):
            self.assertIsNone(clean_job(bad))
        job = clean_job({**good, "metrics": {"loss": 1.5, "text": "no", "nan": float("nan")}, "step": "x", "minutes_left": -1,
                         "error": "see /Users/somebody/file", "extra": "x", "name": ["x"]})
        self.assertEqual((job["metrics"], job["step"], job["minutes_left"], job["name"]), ({"loss": 1.5}, None, None, ""))
        self.assertNotIn("somebody", json.dumps(job))
        self.assertNotIn("extra", job)


class RealServiceTests(unittest.IsolatedAsyncioTestCase):
    """The server's half of the link against the real service, whose backend trains nothing. ssh is not in between."""

    async def asyncSetUp(self):
        self.rig = Rig(self)
        self.assertTrue((await asyncio.to_thread(self.rig.service.ready, lambda *_: None))["passed"])
        self.key = self.rig.service.accept("page")
        folder = self.rig.places.home.parent / "grid"
        (folder / "link").mkdir(mode=0o700, parents=True)
        folder.chmod(0o750)
        os.rename(self.rig.service.link.path, folder / "link" / "link.sock")
        self.link = gpu_mod.Link(folder)
        self.addCleanup(self.link.close)

    async def ask(self, verb, body=b"", **fields):
        return await self.link.ask(self.key, verb, body, timeout=10, **fields)

    def approval(self, tool, arguments, content=None):
        """The digest as Gpu.digest() makes it: from what the service said about itself."""
        sent = hostgpu.host_arguments(tool, arguments, content)
        digest = hostgpu.params_digest(tool, sent, PROGRAM, CREATED, self.shake["backend"], self.shake["device"]["name"])
        return {"program": PROGRAM, "created": CREATED, "approval": "a1-" + tool, "digest": digest}

    async def test_state_upload_job_and_result(self):
        answer, _ = await self.ask("state")
        self.shake = hostgpu.check_handshake(answer["handshake"])
        self.assertEqual(self.shake["state"], "on")
        content = {"size": len(G.EXAMPLES), "sha256": hashlib.sha256(G.EXAMPLES).hexdigest()}
        answer, _ = await self.ask("put_dataset", G.EXAMPLES, name="data", offset=0, **content,
                                   **self.approval("gpu_dataset_upload", {"name": "data"}, content))
        self.assertEqual(answer["dataset"]["lines"], 60)
        arguments = hostgpu.host_arguments("gpu_lora_train", dict(LORA, name="quick", iters=5))
        approval = self.approval("gpu_lora_train", arguments)
        with self.assertRaises(GpuError) as caught:
            await self.ask("submit", tool="gpu_lora_train", arguments={**arguments, "iters": 6}, **approval)
        self.assertEqual(caught.exception.code, "digest")
        answer, _ = await self.ask("submit", tool="gpu_lora_train", arguments=arguments, **approval)
        job = clean_job(answer["job"])
        for _ in range(500):
            job = clean_job((await self.ask("job", program=PROGRAM, job=job["id"]))[0]["job"])
            if job["state"] in hostgpu.JOB_ENDED:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(job["state"], "done", job)
        wanted = {"artifact": "quick", "file": "adapters.safetensors"}
        answer, body = await self.ask("get_artifact", offset=0, **wanted, **self.approval("gpu_artifact_fetch", wanted))
        self.assertEqual((answer["size"], answer["sha256"]), (len(body), hashlib.sha256(body).hexdigest()))

    async def test_pause_cancel_and_off(self):
        for verb, fields in (("pause", {}), ("resume", {}), ("cancel_all", {"program": ""}), ("workspace", {"program": PROGRAM, "created": CREATED}),
                             ("audit_tail", {}), ("off", {})):
            self.assertIs((await self.ask(verb, **fields))[0]["ok"], True, verb)
        with self.assertRaises(GpuSilent):
            for _ in range(200):
                await self.ask("state")
                await asyncio.sleep(0.02)

    async def test_another_key(self):
        with self.assertRaises(GpuSilent):
            await self.link.ask(b"x" * 32, "state", timeout=10)


if __name__ == "__main__":
    unittest.main()
