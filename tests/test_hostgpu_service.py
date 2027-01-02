"""The GPU service: its states, its queue, what it refuses, and that off and stop-all work whatever hangs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from cybertron_common import hostgpu
from cybertron_hostgpu import ctl, service as service_module, state
from cybertron_hostgpu.admin import AdminServer
from cybertron_hostgpu.backends import load
from cybertron_hostgpu.backends.base import owner_key
from cybertron_hostgpu.service import Refused
from hostgpu_support import CREATED, LORA, PROGRAM, LinkClient, Rig, approved


def nothing(*_):
    return None


class TestStates(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)

    def test_starts_closed(self):
        service = self.rig.service
        self.assertEqual(service.state, "off")
        self.assertEqual(service.handshake()["state"], "off")
        with self.assertRaises((OSError, EOFError, ValueError)):
            LinkClient(service.link.path, bytes.fromhex((self.rig.places.run / "key").read_text()), 2)
        with self.assertRaises(Refused):
            service.accept("page")                  # not tested yet

    def test_on_needs_a_hello(self):
        service = self.rig.service
        service.ready(nothing)
        service.accept("page")
        self.assertEqual(service.state, "starting")
        self.rig.clock.ahead += 10
        service.tick()
        self.assertFalse(service.closed.is_set())
        self.rig.clock.ahead += 6
        service.tick()
        self.assertTrue(service.closed.is_set())
        self.assertIn("did not connect", service.reason)
        self.assertFalse((self.rig.places.run / "key").exists())

    def test_handshake_is_valid_and_private(self):
        client = self.rig.connect()
        shake = hostgpu.check_handshake(client.ask("state")["handshake"])
        self.assertEqual((shake["state"], shake["reason"], shake["backend"]), ("on", "", "mac-mlx"))
        self.assertEqual(shake["device"], {"name": "Apple M2 Pro", "memory_gb": 32, "gpu_cores": 19})
        self.assertFalse(shake["capabilities"]["gguf"])
        self.assertNotIn("gpu_convert_gguf", shake["tools"])
        self.assertEqual(shake["limits"]["memory_gb"], 19)
        self.assertTrue(shake["checked"]["passed"])

    def test_a_passed_test_counts_for_the_same_versions_only(self):
        self.assertTrue(self.rig.service.ready(nothing)["passed"])
        self.rig.backend.print = "fp-2"
        self.assertFalse(self.rig.service.checked()["passed"])
        with self.assertRaises(Refused):
            self.rig.service.accept("page")
        self.assertTrue(self.rig.service.ready(nothing)["passed"])      # runs it again by itself

    def test_a_failed_test_says_what_and_hides_paths(self):
        self.rig.backend.preflight_passes = False
        result = self.rig.service.ready(nothing)
        self.assertEqual((result["passed"], result["failure"]), (False, "memory"))
        self.assertNotIn("somebody", json.dumps(result["steps"]))
        self.assertNotIn("secret", json.dumps(result["steps"]))

    def test_a_changed_record_fails_the_test(self):
        service = self.rig.service
        service.ready(nothing)
        path = service.audit.path
        path.write_bytes(path.read_bytes().replace(b"This Mac can run", b"This Mac can rum"))
        result = service.test(nothing)
        self.assertFalse(result["passed"])
        self.assertEqual(result["steps"][-1]["name"], "record")

    def test_the_sandbox_test_runs_at_every_turning_on(self):
        self.rig.service.ready(nothing)
        self.rig.backend.self_test_text = "This version of macOS can no longer keep a job in its folder."
        self.assertEqual(self.rig.service.ready(nothing)["failure"], "sandbox")

    def test_halted(self):
        client = self.rig.connect()
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        self.rig.service.stop_all("terminal")
        self.assertTrue(state.halted(self.rig.places.home))
        self.assertEqual(self.rig.service.book.find(job)["state"], "cancelled")
        with self.assertRaises((OSError, EOFError, ValueError)):
            client.ask("state")
        again = self.rig.start()
        with self.assertRaises(Refused) as caught:
            again.accept("page")
        self.assertEqual(caught.exception.code, "halted")

    def test_a_halt_mark_is_noticed_at_the_next_tick(self):
        self.rig.connect()
        (self.rig.places.home / state.HALT).touch()
        self.assertEqual(self.rig.submit()["code"], "halted")
        self.rig.service.tick()
        self.assertTrue(self.rig.service.closed.is_set())
        self.assertEqual(self.rig.service.state, "halted")

    def test_the_administrators_lock_turns_it_off(self):
        self.rig.connect()
        with mock.patch.object(state, "ADMIN_LOCK", self.rig.places.home):
            self.rig.service.tick()
        self.assertTrue(self.rig.service.closed.is_set())

    def test_off_over_the_link_is_answered_first(self):
        client = self.rig.connect()
        self.assertEqual(client.ask("off"), {"ok": True})
        self.assertTrue(self.rig.service.closed.wait(10))
        saved = json.loads((self.rig.places.home / state.STATE).read_text())
        self.assertEqual((saved["state"], saved["reason"], saved["by"]), ("off", "Turned off in Settings.", "page"))

    def test_a_service_that_nobody_opens_ends_itself(self):
        service = self.rig.service
        for _ in range(4):                  # while the launcher is at it, it stays
            self.rig.clock.ahead += 40
            service.ask("status", {}, nothing)
            service.tick()
        self.rig.clock.ahead += 8 * 3600    # sleep
        service.tick()
        self.rig.clock.ahead += 40
        service.tick()
        self.assertFalse(service.closed.is_set())
        self.rig.clock.ahead += 40
        service.tick()
        self.assertTrue(service.closed.is_set())

    def test_a_long_test_is_not_idle(self):
        service = self.rig.service
        service._testing = True
        for _ in range(4):
            self.rig.clock.ahead += 40
            service.tick()
        self.assertFalse(service.closed.is_set())

    def test_nothing_over_the_link_turns_it_on(self):
        for word in ("on", "accept", "ready", "clear-halt", "install", "limits"):
            self.assertNotIn(word, hostgpu.LINK_VERBS)

    def test_backend_that_cannot_look(self):
        with mock.patch.object(self.rig, "make", side_effect=self.rig.make):
            with mock.patch("hostgpu_support.FakeBackend.detect", side_effect=RuntimeError("/Users/somebody/x broke")):
                service = self.rig.start()
        self.assertEqual(service.device, "")
        text = service.audit.entries()[-1]["text"]
        self.assertNotIn("somebody", text)

    def test_no_backend(self):
        backend = load("none", self.rig.places)
        self.assertEqual(backend.name, "none")
        self.assertFalse(backend.detect()["usable"])
        self.assertEqual(load("linux-rocm", self.rig.places).name, "none")


class TestSilence(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.rig.connect()
        self.alive = self.rig.places.run / "helper-alive"

    def pass_time(self, seconds: float, helper: bool):
        """In ticks of 50 seconds: one that is longer looks like a Mac that slept."""
        for _ in range(int(seconds / 50)):
            self.rig.clock.ahead += 50
            if helper:
                self.alive.touch()
                os.utime(self.alive, (self.rig.clock(), self.rig.clock()))
            self.rig.service.tick()

    def test_without_server_and_helper_it_turns_itself_off(self):
        self.pass_time(550, helper=False)
        self.assertFalse(self.rig.service.closed.is_set())
        self.pass_time(100, helper=False)
        self.assertTrue(self.rig.service.closed.is_set())
        self.assertIn("10 minutes", self.rig.service.reason)

    def test_without_the_helper_the_server_does_not_keep_it_on(self):
        for number in range(13):
            self.assertFalse(number < 12 and self.rig.service.closed.is_set())
            self.rig.clock.ahead += 50
            self.rig.service._on_heard()
            self.rig.service.tick()
        self.assertTrue(self.rig.service.closed.is_set())

    def test_with_a_helper_the_job_is_paused(self):
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        self.pass_time(700, helper=True)
        self.assertFalse(self.rig.service.closed.is_set())
        self.assertIn("did not answer for 10 minutes", self.rig.until(job, "paused")["paused_reason"])

    def test_sleep_pauses_and_is_not_silence(self):
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        self.rig.clock.ahead += 8 * 3600
        self.rig.service.tick()
        self.assertEqual(self.rig.until(job, "paused")["paused_reason"], "This Mac was asleep.")
        self.pass_time(550, helper=False)
        self.assertFalse(self.rig.service.closed.is_set())
        self.pass_time(100, helper=False)
        self.assertTrue(self.rig.service.closed.is_set())


class TestJobs(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.client = self.rig.connect()

    def test_a_job_runs_to_its_end(self):
        answer = self.rig.submit("quick", iters=5)
        self.assertEqual(answer["job"]["steps"], 5)
        job = self.rig.until(answer["job"]["id"], "done")
        self.assertEqual((job["step"], job["error"], job["metrics"]["peak_memory_gb"]), (5, "", 3.5))
        self.assertEqual(set(job), {
            "id", "program", "tool", "state", "place", "step", "steps", "minutes_left", "created_at", "started_at",
            "finished_at", "model", "name", "unit", "approval", "digest", "metrics", "error", "paused_reason",
            "resumed_from"})
        self.assertEqual(self.rig.notified, ["job"])
        usage = self.client.ask("state")["usage"]
        self.assertEqual(usage["jobs_today"], 1)
        workspace = self.client.ask("workspace", program=PROGRAM, created=CREATED)
        self.assertEqual(workspace["results"][0]["files"], [{"name": "adapters.safetensors", "bytes": 3000}])
        self.assertEqual(set(workspace["models"][0]), {"id", "title", "billions", "bits", "fused"})

    def test_three_wait_and_the_next_is_refused(self):
        first = self.rig.submit()["job"]["id"]
        self.rig.until(first, "running")
        places = [self.rig.submit()["job"]["place"] for _ in range(3)]
        self.assertEqual(places, [1, 2, 3])
        answer = self.rig.submit()
        self.assertEqual((answer["ok"], answer["code"]), (False, "full"))

    def test_two_jobs_cannot_make_the_same_result(self):
        first = self.rig.submit("same")["job"]["id"]
        answer = self.rig.submit("same")
        self.assertEqual((answer["ok"], answer["code"]), (False, "name"))
        arguments = dict(LORA, name="same")
        other = self.client.ask("submit", tool="gpu_lora_train", arguments=arguments,
                                **approved(self.rig.service, "gpu_lora_train", arguments, program="other"))
        self.assertTrue(other["ok"], other)
        self.client.ask("cancel", program=PROGRAM, job=first)
        self.rig.until(first, "cancelled")
        self.assertTrue(self.rig.submit("same")["ok"])

    def test_what_was_approved_is_computed_again(self):
        good = approved(self.rig.service, "gpu_lora_train", LORA)
        for change in ({"arguments": dict(LORA, iters=51)}, {"program": "other"}, {"created": "2027-01-02T00:00:00Z"},
                       {"digest": "0" * 64}):
            answer = self.client.ask("submit", **{"tool": "gpu_lora_train", "arguments": LORA, **good, **change})
            self.assertEqual((answer["ok"], answer["code"]), (False, "digest"), change)
        incomplete = {key: value for key, value in LORA.items() if key != "rank"}
        answer = self.client.ask("submit", tool="gpu_lora_train", arguments=incomplete, **good)
        self.assertEqual(answer["code"], "arguments")
        self.assertEqual(self.rig.service.book.jobs, [])
        self.assertIn("approval.refused", self.rig.events())

    def test_one_approval_is_one_job(self):
        fields = {"tool": "gpu_lora_train", "arguments": LORA, **approved(self.rig.service, "gpu_lora_train", LORA, "ap-1")}
        one, two = self.client.ask("submit", **fields), self.client.ask("submit", **fields)
        self.assertEqual(one["job"]["id"], two["job"]["id"])            # the same message again
        other = dict(LORA, iters=60)
        answer = self.client.ask("submit", tool="gpu_lora_train", arguments=other,
                                 **approved(self.rig.service, "gpu_lora_train", other, "ap-1"))
        self.assertEqual(answer["code"], "used")

    def test_unsupported_tools(self):
        arguments = hostgpu.check_arguments("gpu_fuse", {"model": "a", "adapter": "b", "name": "c"})
        answer = self.client.ask("submit", tool="gpu_fuse", arguments=arguments,
                                 **approved(self.rig.service, "gpu_fuse", arguments))
        self.assertEqual(answer["code"], "unsupported")

    def test_pause_and_resume_continue_the_same_job(self):
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        while not self.rig.job(job)["step"]:
            time.sleep(0.01)
        waiting = self.rig.submit()["job"]["id"]
        self.assertTrue(self.client.ask("pause")["ok"])
        held = self.rig.until(job, "paused")
        self.assertEqual(held["paused_reason"], "Paused in Settings.")
        self.assertEqual(self.client.ask("state")["handshake"]["state"], "paused")
        self.assertEqual(self.rig.job(waiting)["state"], "queued")
        self.assertTrue(self.client.ask("resume")["ok"])
        again = self.rig.until(job, "running")                          # before the one that waited
        self.assertEqual(again["resumed_from"], held["step"])
        self.assertEqual((again["approval"], again["digest"]), (held["approval"], held["digest"]))
        end = time.monotonic() + 5
        while len(self.rig.backend.started) < 2 and time.monotonic() < end:
            time.sleep(0.01)
        started = self.rig.backend.started[-1]
        self.assertEqual((started["resume"], started["finished_steps"]), (True, held["step"]))
        self.assertEqual(self.rig.notified, ["job"])

    def test_a_resume_with_more_in_it_is_refused(self):
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        self.client.ask("pause")
        self.rig.until(job, "paused")
        for extra in ({"job": job}, {"arguments": {}}, {"iters": 5}):
            answer = self.client.ask("resume", **extra)
            self.assertEqual((answer["ok"], answer["code"]), (False, "unknown"))
        self.assertEqual(self.rig.job(job)["state"], "paused")
        self.assertIn("link.refused", self.rig.events())

    def test_one_pause_for_page_terminal_and_service(self):
        service = self.rig.service
        service.pause("terminal", "Paused in the terminal.")
        service.pause("auto", "This Mac is short of memory.")
        self.assertEqual(service.paused["by"], "terminal")
        self.client.ask("resume")
        self.assertIsNone(service.paused)
        service.pause("auto", "This Mac is short of memory.")
        self.client.ask("pause")
        self.assertEqual(service.paused["by"], "page")
        self.assertEqual([entry["who"] for entry in service.audit.entries() if entry["event"] == "pause"],
                         ["terminal", "auto", "page"])

    def test_memory_pressure(self):
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        self.rig.pressure = 2
        for _ in range(4):
            self.rig.clock.ahead += 16
            self.rig.service.tick()
        self.assertEqual(self.rig.until(job, "paused")["paused_reason"], "This Mac is short of memory.")

    def test_cancel_only_ones_own(self):
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        self.assertEqual(self.client.ask("cancel", program="other", job=job)["code"], "missing")
        self.client.ask("cancel", program=PROGRAM, job=job)
        self.assertEqual(self.rig.until(job, "cancelled")["error"], "Cancelled.")

    def test_cancel_all(self):
        jobs = [self.rig.submit()["job"]["id"] for _ in range(3)]
        self.assertEqual(self.client.ask("cancel_all", program="other")["cancelled"], 0)
        self.assertEqual(self.client.ask("cancel_all", program="")["cancelled"], 3)
        for job in jobs:
            self.rig.until(job, "cancelled")

    def test_totals_of_a_day(self):
        book = self.rig.service.book
        book.spend(12 * 3600, self.rig.clock())
        answer = self.rig.submit()
        self.assertEqual(answer["code"], "limit")
        self.rig.clock.ahead += 24 * 3600 + 5
        self.assertTrue(self.rig.submit("quick", iters=2)["ok"])
        with mock.patch.dict(hostgpu.LIMITS, jobs_per_day=1):
            self.assertEqual(self.rig.submit()["code"], "limit")

    def test_a_job_over_its_time_is_stopped(self):
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        self.rig.service.book.find(job)["seconds"] = 6 * 3600 + 100
        self.rig.service.tick()
        self.assertIn("longer than it is allowed (6 hours)", self.rig.until(job, "failed")["error"])

    def test_the_self_test_runs_before_each_job(self):
        self.rig.backend.self_test_text = "The safety check did not pass."
        job = self.rig.submit()["job"]["id"]
        self.assertEqual(self.rig.until(job, "failed")["error"], "The safety check did not pass.")
        self.assertEqual(self.rig.backend.started, [])

    def test_a_job_that_was_edited_on_disk_is_not_started(self):
        self.client.ask("pause")
        job = self.rig.submit()["job"]["id"]
        self.rig.service.book.find(job)["arguments"]["iters"] = 4999
        self.client.ask("resume")
        self.assertIn("not what was approved", self.rig.until(job, "failed")["error"])
        self.assertEqual(self.rig.backend.started, [])

    def test_errors_are_cleaned(self):
        for error in (hostgpu.HostGpuError("no /Users/somebody/.ssh/id\x1b[31m here"), ):
            with mock.patch.object(self.rig.backend, "start", side_effect=error):
                text = self.rig.until(self.rig.submit()["job"]["id"], "failed")["error"]
            self.assertNotIn("somebody", text)
            self.assertNotIn("\x1b", text)
        with mock.patch.object(self.rig.backend, "start", side_effect=RuntimeError("secret detail")):
            job = self.rig.until(self.rig.submit()["job"]["id"], "failed")
        self.assertEqual(job["error"], "Something went wrong.")

    def test_numbers_that_are_not_json(self):
        cleaned = self.rig.service._clean_metrics({"a": float("nan"), "b": float("inf"), "c": "/Users/somebody/x", "d": [1]})
        self.assertEqual(cleaned, {"a": None, "b": None, "c": "[path]"})


class TestHanging(unittest.TestCase):
    """A backend that never answers, with a real process behind it."""

    def setUp(self):
        self.rig = Rig(self)
        self.rig.backend.hangs = True
        self.rig.connect()
        self.job = self.rig.submit()["job"]["id"]
        self.rig.until(self.job, "running")
        end = time.monotonic() + 5
        while not (self.rig.places.run / "groups").exists() and time.monotonic() < end:
            time.sleep(0.01)
        self.process = self.rig.service._run.handle._process

    def test_stop_all(self):
        began = time.monotonic()
        self.rig.service.stop_all("terminal")
        self.assertLess(time.monotonic() - began, 12)
        self.assertIsNotNone(self.process.wait(5))
        self.assertEqual(self.rig.service.book.find(self.job)["state"], "cancelled")

    def test_cancel_goes_on_without_the_backend(self):
        self.rig.client.ask("cancel", program=PROGRAM, job=self.job)
        for _ in range(3):
            self.rig.clock.ahead += 13
            self.rig.service.tick()
        self.assertIsNotNone(self.process.wait(5))
        self.assertEqual(self.rig.until(self.job, "cancelled")["state"], "cancelled")
        self.rig.backend.hangs = False
        self.assertEqual(self.rig.until(self.rig.submit("quick", iters=2)["job"]["id"], "done")["state"], "done")

    def test_a_job_left_by_a_crash_is_ended(self):
        groups = (self.rig.places.run / "groups").read_text()
        self.assertEqual(int(groups), self.process.pid)
        with mock.patch.object(service_module.Service, "_take_back_jobs"):
            second = Rig(self)
            (second.places.run / "groups").write_text(groups + "1\n")
            second.start()
        self.rig.service.stop_all("terminal")
        self.assertIsNotNone(self.process.wait(5))
        self.assertIn("job.leftover", second.events())


class TestLeftovers(unittest.TestCase):
    def test_processes_the_backend_finds_are_ended_at_the_start(self):
        """The list in run/ is gone too; the backend knows its own by their command line."""
        rig = Rig(self)
        rig.service.off("test")
        ours, other = (subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)", name], start_new_session=True)
                       for name in ("cybertron_hostgpu.runner", "something-else"))
        for process in (ours, other):
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
        with mock.patch.object(rig.make, "leftover", return_value=[ours.pid, other.pid]):
            rig.start()
        self.assertEqual(ours.wait(5), -9)
        self.assertIsNone(other.poll(), "not one of ours, whatever the backend says")
        self.assertEqual(rig.events().count("job.leftover"), 1)
        self.assertEqual(rig.service.state, "off")


class TestSaves(unittest.TestCase):
    """What a job had saved when it failed or was cancelled."""

    DAY = 24 * 3600

    def setUp(self):
        self.rig = Rig(self)
        self.rig.connect()
        self.job = self.rig.submit()["job"]["id"]
        self.rig.until(self.job, "running")
        self.folder = self.rig.places.jobs / owner_key(PROGRAM, CREATED) / self.job
        (self.folder / "saves").mkdir(parents=True)
        (self.folder / "saves" / "adapter").write_bytes(b"w" * 5000)

    def later(self, days: float) -> None:
        """Pushes the clock, as if the server had been heard all the time."""
        self.rig.clock.ahead += days * self.DAY
        self.rig.service._tidy()

    def test_seven_days_and_they_count_until_then(self):
        self.rig.client.ask("cancel", program=PROGRAM, job=self.job)
        self.rig.until(self.job, "cancelled")
        self.rig.service.tick()
        self.assertEqual(self.rig.service.usage()["workspace_bytes"], 5000)
        self.later(6.9)
        self.assertTrue(self.folder.exists())
        self.later(0.2)
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.rig.service.usage()["workspace_bytes"], 0)
        entry = [entry for entry in self.rig.service.audit.entries() if entry["event"] == "job.saves_removed"]
        self.assertEqual([one["data"]["job"] for one in entry], [self.job])
        self.later(10)
        self.assertEqual(self.rig.events().count("job.saves_removed"), 1)

    def test_a_paused_job_keeps_them(self):
        self.rig.client.ask("pause")
        self.rig.until(self.job, "paused")
        self.later(30)
        self.assertTrue(self.folder.exists())

    def test_at_the_start_and_for_jobs_nobody_knows(self):
        self.rig.service.off("terminal")
        places = self.rig.places
        unknown, outside = places.jobs / "gone~1" / "job-old", places.home / "outside"
        for folder in (unknown, outside):
            folder.mkdir(parents=True)
            (folder / "x").write_bytes(b"x")
        (places.jobs / "gone~1" / "job-link").symlink_to(outside)
        self.rig.clock.ahead += 8 * self.DAY
        self.rig.start()
        self.assertFalse(self.folder.exists() or unknown.exists())
        self.assertTrue((outside / "x").exists())


class TestUpgrade(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.rig.connect()
        self.running = self.rig.submit()["job"]["id"]
        self.rig.until(self.running, "running")
        self.waiting = self.rig.submit()["job"]["id"]

    def test_approved_jobs_go_on_after_an_upgrade(self):
        self.rig.service.off("upgrade", keep_jobs=True)
        self.assertEqual([job["state"] for job in self.rig.service.book.jobs], ["paused", "paused"])
        self.rig.start()
        self.rig.connect()
        again = self.rig.until(self.running, "running")
        self.assertIsNotNone(again["resumed_from"])
        self.assertEqual(self.rig.service.book.find(self.waiting)["state"], "queued")

    def first_try_fails(self) -> None:
        self.rig.service.off("upgrade", keep_jobs=True)
        service = self.rig.start()
        service.ready(nothing)
        service.accept("upgrade", 20)
        self.rig.clock.ahead += 30
        service.tick()
        self.assertTrue(service.closed.is_set())

    def test_a_first_try_that_fails_keeps_them(self):
        self.first_try_fails()
        self.assertEqual({job["state"] for job in self.rig.service.book.jobs}, {"paused"})
        self.rig.start()
        self.rig.connect()
        self.rig.until(self.running, "running")
        self.rig.service.off("no-hello")            # from the hello on they are jobs like all others
        self.assertEqual({job["state"] for job in self.rig.service.book.jobs}, {"cancelled"})

    def test_off_after_such_a_try_ends_them(self):
        self.first_try_fails()
        self.rig.start().off("page")
        self.assertEqual({job["state"] for job in self.rig.service.book.jobs}, {"cancelled"})

    def test_off_while_no_service_ran_ends_them(self):
        self.first_try_fails()
        (self.rig.places.home / state.END_JOBS).touch()
        self.rig.start()
        self.assertEqual({job["state"] for job in self.rig.service.book.jobs}, {"cancelled"})
        self.assertFalse((self.rig.places.home / state.END_JOBS).exists())

    def test_the_server_gets_two_minutes_after_an_upgrade(self):
        for who, seconds in (("page", 15), ("upgrade", 120)):
            self.rig.service.off("test")
            service = self.rig.start()
            service.ready(nothing)
            service.ask("accept", {"who": who}, nothing)
            for _ in range(seconds // 5 - 1):           # in small steps: one large one would look like sleep
                self.rig.clock.ahead += 5
                service.tick()
            self.assertFalse(service.closed.is_set(), who)
            self.rig.clock.ahead += 10
            service.tick()
            self.assertTrue(service.closed.is_set(), who)

    def test_not_when_they_are_not_what_was_approved(self):
        self.rig.service.off("upgrade", keep_jobs=True)
        self.rig.start(device="Another Mac")
        self.assertEqual({job["state"] for job in self.rig.service.book.jobs}, {"failed"})

    def test_every_other_off_ends_them(self):
        self.rig.service.off("stop")
        self.assertEqual({job["state"] for job in self.rig.service.book.jobs}, {"cancelled"})

    def test_a_crash_ends_them(self):
        path = self.rig.places.home / state.JOBS
        saved = path.read_bytes()
        self.rig.service.off("test")
        path.write_bytes(saved)                     # as the service left it when it was running
        self.rig.start()
        self.assertEqual({job["state"] for job in self.rig.service.book.jobs}, {"failed"})
        self.assertIn("stopped while it waited or ran", self.rig.service.book.jobs[0]["error"])


class TestFiles(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.client = self.rig.connect()
        self.data = b'{"text": "hello"}\n' * 100_000

    def put(self, data: bytes, offset: int = 0, body: bytes | None = None, approval: str = "ap-up", **more) -> dict:
        arguments = {"name": "data", "size": len(data), "sha256": hostgpu.sha256(data)}
        fields = {**arguments, "offset": offset, **approved(self.rig.service, "gpu_dataset_upload", arguments, approval)}
        return self.client.ask("put_dataset", data[offset:offset + hostgpu.CHUNK] if body is None else body,
                               **{**fields, **more})

    def test_upload_in_pieces(self):
        first = self.put(self.data)
        self.assertEqual(first["next"], hostgpu.CHUNK)
        self.assertEqual(self.put(self.data, hostgpu.CHUNK + 5)["next"], hostgpu.CHUNK)     # a gap is not filled in
        last = self.put(self.data, hostgpu.CHUNK)
        self.assertEqual(last["dataset"], {"id": "data", "lines": 100_000, "bytes": len(self.data)})
        self.assertEqual(self.put(self.data, hostgpu.CHUNK)["dataset"]["id"], "data")       # the answer was lost
        self.assertEqual(self.client.ask("workspace", program=PROGRAM, created=CREATED)["datasets"][0]["lines"], 100_000)
        self.assertEqual(self.client.ask("workspace", program="other", created=CREATED)["datasets"], [])
        self.assertEqual(list(self.rig.places.incoming.iterdir()), [])

    def test_what_arrives_has_to_be_what_was_approved(self):
        data = b'{"text": "a"}\n'
        self.assertEqual(self.put(data, body=b'{"text": "b"}\n')["code"], "digest")
        self.assertEqual(self.put(data, body=data + b"x")["code"], "size")
        self.assertEqual(self.put(data, sha256="0" * 64)["code"], "digest")
        self.assertEqual(self.put(data, name="other")["code"], "digest")
        bad = self.put(b"bad\n")
        self.assertEqual(bad["code"], "backend")
        self.assertNotIn("/tmp", bad["error"])
        self.assertEqual(list(self.rig.places.incoming.iterdir()), [])

    def test_too_large(self):
        arguments = {"name": "data", "size": 101 * hostgpu.MB, "sha256": "0" * 64}
        answer = self.client.ask("put_dataset", b"x", offset=0, **arguments,
                                 **approved(self.rig.service, "gpu_dataset_upload", arguments))
        self.assertEqual(answer["code"], "limit")

    def fetch(self, offset: int = 0, file: str = "adapters.safetensors", **more) -> tuple:
        arguments = {"artifact": "quick", "file": file}
        return self.client.ask_raw({"verb": "get_artifact", "offset": offset, **arguments,
                                    **approved(self.rig.service, "gpu_artifact_fetch", arguments), **more})

    def test_fetch(self):
        self.rig.until(self.rig.submit("quick", iters=2)["job"]["id"], "done")
        path = self.rig.places.outputs / owner_key(PROGRAM, CREATED) / "quick" / "adapters.safetensors"
        path.write_bytes(os.urandom(hostgpu.CHUNK + 10))
        content, one = self.fetch()
        _, two = self.fetch(hostgpu.CHUNK)
        self.assertEqual(one + two, path.read_bytes())
        self.assertEqual((content["size"], content["sha256"]), (len(one + two), hostgpu.sha256(one + two)))
        self.assertEqual(self.fetch(file="other.json")[0]["code"], "backend")
        self.assertEqual(self.fetch(digest="0" * 64)[0]["code"], "digest")
        self.assertEqual(self.fetch(offset=hostgpu.CHUNK * 9)[0]["code"], "size")

    def test_a_program_made_again_sees_nothing_of_the_old_one(self):
        self.put(b'{"text": "a"}\n')
        again = "2027-02-02T00:00:00Z"
        self.assertEqual(self.client.ask("workspace", program=PROGRAM, created=again)["datasets"], [])    # before its first own
        arguments = {"name": "new", "size": 14, "sha256": hostgpu.sha256(b'{"text": "b"}\n')}
        self.client.ask("put_dataset", b'{"text": "b"}\n', offset=0, **arguments,
                        **approved(self.rig.service, "gpu_dataset_upload", arguments, created=again))
        rows = self.client.ask("workspace", program=PROGRAM, created=again)["datasets"]
        self.assertEqual([row["id"] for row in rows], ["new"])

    def test_answers_stay_below_the_limit_of_a_message(self):
        rows = [{"id": "r%d" % number, "kind": "adapter", "model": "tiny", "files": [{"name": "a.json", "bytes": 1}] * 3}
                for number in range(2000)]
        self.put(b'{"text": "a"}\n')
        with mock.patch.object(self.rig.backend, "results", return_value=rows):
            answer = self.client.ask("workspace", program=PROGRAM, created=CREATED)
        self.assertEqual(answer["results"][-1]["id"], "r1999")


class TestLauncherSide(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.admin = AdminServer(self.rig.places.run / "admin.sock", self.rig.service.ask)
        self.addCleanup(self.admin.close)

    def ctl(self, *words) -> tuple[int, str]:
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = ctl.main(["--home", str(self.rig.places.home), *words])
        return code, out.getvalue()

    def test_the_whole_way(self):
        code, out = self.ctl("ready")
        self.assertEqual((code, out.splitlines()), (0, ["progress 1 2 The GPU works", "passed"]))
        code, key = self.ctl("--who", "page", "accept")
        self.assertRegex(key, r"^[0-9a-f]{64}\n$")
        self.assertEqual(self.ctl("hello", "1")[0], 1)
        client = LinkClient(self.rig.service.link.path, bytes.fromhex(key.strip()))
        self.assertEqual(self.ctl("hello", "5")[0], 0)
        self.assertIn("STATE=on\n", self.ctl("status")[1])
        self.assertIn("CONNECTED=true\n", self.ctl("status")[1])
        self.ctl("pause")
        self.assertEqual(client.ask("state")["handshake"]["state"], "paused")
        self.ctl("resume")
        self.assertEqual(self.ctl("off")[0], 0)
        self.assertTrue(self.rig.service.closed.is_set())
        self.assertIn("[page]", self.ctl("log")[1])
        self.assertEqual(self.ctl("verify")[0], 0)

    def test_a_failed_test(self):
        self.rig.backend.preflight_passes = False
        code, out = self.ctl("test")
        self.assertEqual(code, 1)
        self.assertTrue(out.splitlines()[-1].startswith("failed memory The guard did not work."), out)

    def test_nobody_there(self):
        self.admin.close()
        self.assertEqual(self.ctl("status")[0], ctl.NO_SERVICE)

    def test_relink_keeps_the_job_and_changes_the_key(self):
        client = self.rig.connect()
        job = self.rig.submit()["job"]["id"]
        self.rig.until(job, "running")
        old = self.rig.key
        key = bytes.fromhex(self.ctl("accept")[1].strip())
        self.assertNotEqual(key, old)
        with self.assertRaises((OSError, EOFError, ValueError)):
            client.ask("state")
        again = LinkClient(self.rig.service.link.path, key)
        self.assertEqual(again.ask("job", program=PROGRAM, job=job)["job"]["state"], "running")

    def test_a_relink_without_a_hello_turns_it_off(self):
        self.rig.connect()
        self.ctl("accept")
        for _ in range(3):
            self.rig.clock.ahead += 45
            self.rig.service.tick()
        self.assertTrue(self.rig.service.closed.is_set())


class TestProcess(unittest.TestCase):
    """The real command, with the backend that can do nothing."""

    def test_start_ask_and_end(self):
        rig = Rig(self)
        rig.service.off("test")
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(path for path in sys.path if path))
        command = [sys.executable, "-m", "cybertron_hostgpu", "--home", str(rig.places.home), "--backend", "none"]
        process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        home, end = rig.places.home, time.monotonic() + 20
        while ctl.ask(home, "status", 2) is None and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual((rig.places.run / "service.pid").read_text().strip(), str(process.pid))
        for name in ("link.sock", "admin.sock", "key"):
            self.assertEqual((rig.places.run / name).stat().st_mode & 0o777, 0o600, name)
        self.assertEqual(subprocess.run(command, env=env, capture_output=True, timeout=30).returncode, 1)   # only one
        self.assertFalse(ctl.ask(home, "test", 10)["result"]["passed"])
        self.assertTrue(ctl.ask(home, "off", 10)["ok"])
        self.assertEqual(process.wait(15), 0)
        self.assertFalse((rig.places.run / "service.pid").exists())


class TestNotify(unittest.TestCase):
    def test_fixed_text_as_an_argument(self):
        with mock.patch.object(service_module.sys, "platform", "darwin"), \
                mock.patch.object(service_module.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertTrue(service_module.notify("job"))
        command = run.call_args[0][0]
        self.assertEqual(command[-2:], ["A GPU job has started on this Mac.", "Cybertron"])
        self.assertNotIn("A GPU job", " ".join(command[:-2]))

    def test_a_notification_that_fails_is_written_down(self):
        rig = Rig(self)
        rig.service._notify = lambda key: False
        rig.connect()
        rig.until(rig.submit("quick", iters=2)["job"]["id"], "done")
        self.assertIn("notify.failed", rig.events())


if __name__ == "__main__":
    unittest.main()
