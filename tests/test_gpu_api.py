"""/api/gpu: what the page shows and what it can do."""

from __future__ import annotations

import os
import time
import unittest
from unittest import mock

import gpu_support as G
import test_runtime_support as S
from test_foundation_support import Harness

from cybertron import gpu as gpu_mod
from cybertron_common import hostgpu

KEYS = {"state", "reason", "help", "platform", "locked", "can_switch", "preview", "device", "largest_billions", "offer", "offer_digest", "free_gb",
        "memory_in_use_gb", "progress", "checked", "jobs", "usage", "limits", "guide", "sudo_programs", "was_on", "host_update", "connected",
        "comes_back", "last_test", "tools"}
TURNS_SOMETHING_ON = (("on", {"offer_digest": ""}), ("clear-halt", {}), ("converter", {"offer_digest": ""}), ("models", {"name": "sim-3b-4bit", "add": True}),
                      ("remove-install", {}), ("ollama", {"program": "scout", "model": "m", "name": "n"}))


class DocumentTests(G.GpuCase):
    async def test_the_fields(self):
        document = await self.document()
        self.assertEqual(set(document), KEYS)
        self.assertEqual((document["state"], document["platform"], document["can_switch"], document["reason"]), ("off", "mac", True, ""))
        self.assertEqual((document["tools"], document["last_test"], document["comes_back"], document["progress"]), ([], None, False, None))
        self.assertEqual((document["device"]["name"], document["largest_billions"]), ("Simulated chip", hostgpu.largest_model(32)))
        document = await self.turn_on()
        self.assertEqual(set(document), KEYS)
        self.assertEqual((document["state"], document["checked"]["passed"], document["was_on"]), ("on", True, True))
        self.assertEqual(document["tools"], hostgpu.usable_tools(self.sim.handshake()))
        self.assertEqual(document["limits"]["memory_gb"], hostgpu.memory_limit_gb(32))
        self.assertEqual((await self.call("GET", "/api/state"))["gpu"], {"available": True, "state": "on"})

    async def test_the_setup_is_shown(self):
        phases, tell = [], self.sim.progress

        def note(request, phase, *rest, **more):        # a look from outside can miss a short one on a busy machine
            phases.append(phase)
            tell(request, phase, *rest, **more)
        self.sim.progress = note
        digest = (await self.document())["offer_digest"]
        document = await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": digest})
        self.assertEqual((document["state"], document["progress"]["phase"]), ("setting_up", "waiting"))
        self.assertEqual((document["progress"]["request"], document["was_on"]), ("on", False))      # it is not on yet
        await S.wait_until(lambda: self.gpu.state()[0] == "on")
        await S.wait_until(lambda: self.gpu.seen.progress["phase"] == "done")
        self.assertEqual((await self.document())["progress"]["request"], "on")
        self.assertEqual([p for p in ("downloading", "installing", "testing", "starting") if p not in phases], [])
        actions = await self.actions()
        for action in ("gpu.on_requested", "gpu.setup_started", "gpu.mode_on"):
            self.assertIn(action, actions)

    async def test_off_during_the_setup(self):
        self.sim.step = 0.2
        digest = (await self.document())["offer_digest"]
        await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": digest})
        await S.wait_until(lambda: (self.gpu.seen.progress or {}).get("phase") == "downloading")
        answer = await self.call("POST", "/api/gpu/test", {}, expect=409)
        self.assertEqual(answer["code"], "gpu_busy")
        await self.call("POST", "/api/gpu/off", {})
        await S.wait_until(lambda: self.gpu.seen.progress["phase"] == "stopped")
        self.assertEqual(((await self.document())["state"], self.sim.key), ("off", None))

    async def test_why_it_is_not_possible(self):
        for situation, word in (("no-gpu", "Apple chip"), ("too-little-memory", "This Mac has too little memory to train models."), ("not-yet", "not ready"),
                                ("old-system", "too old"), ("halted", "stopped for safety"), ("locked", "locked")):
            self.sim.offer["situation"] = situation
            self.sim.write("offer.json", self.sim.offer)
            document = await self.document()
            self.assertIn(word, document["reason"], situation)
            self.assertEqual(document["can_switch"], False)
            await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": document["offer_digest"]},
                            expect=403 if situation == "locked" else 409)
        self.sim.offer.update(situation="ready", released=False)
        self.sim.publish()
        self.assertEqual((await self.document())["state"], "unavailable")
        self.sim.offer.update(released=True, device={"name": "Small chip", "memory_gb": 8, "gpu_cores": 8})
        self.sim.publish()
        self.assertIn("too little memory", (await self.document())["reason"])

    async def test_the_helper_is_gone(self):
        self.sim.helper = False
        old = time.time() - gpu_mod.HEARD_SECONDS - 5
        os.utime(self.sim.folder / "beside.json", (old, old))
        document = await self.document()
        self.assertEqual(document["state"], "unavailable")
        self.assertIn("Open the Cybertron app", document["reason"])
        answer = await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": document["offer_digest"]}, expect=409)
        self.assertEqual((answer["code"], self.grid.gpu_requests), ("gpu_unavailable", []))
        await self.call("POST", "/api/gpu/off", {})             # this one always works
        self.assertEqual(self.grid.gpu_requests[-1][:4], "off ")

    async def test_no_answer_leaves_a_way_to_turn_it_off(self):
        self.assertIs((await self.document())["connected"], False)
        self.assertIs((await self.turn_on())["connected"], True)
        self.sim.deaf = True
        self.gpu._answered = self.gpu._key_since = -1e9
        with mock.patch.object(gpu_mod, "SILENT_SECONDS", 1e12):
            document = await self.document()
            self.assertEqual((document["state"], document["connected"], document["can_switch"]), ("unavailable", True, False))
            with mock.patch.object(gpu_mod, "OFF_SECONDS", 0.2):
                document = await self.call("POST", "/api/gpu/off", {})
        self.assertEqual((document["state"], document["connected"], self.sim.key), ("off", False, None))

    async def test_a_request_that_nobody_takes(self):
        self.sim.helper = False
        with mock.patch.object(gpu_mod, "REQUEST_SECONDS", 0.1):
            await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": (await self.document())["offer_digest"]})
            await S.wait_until(lambda: self.gpu._failed)
        document = await self.document()
        self.assertEqual((document["state"], document["progress"]["phase"]), ("off", "failed"))
        self.assertIn("Open the Cybertron app", document["progress"]["message"])
        self.assertEqual((document["progress"]["request"], document["was_on"]), ("on", False))
        await self.sim.connect()                                # it came all the same
        document = await self.state_is("on")
        self.assertEqual((document["progress"], document["was_on"]), (None, True))

    async def test_progress_of_a_helper_that_went_away(self):
        self.sim.helper = False
        self.sim.progress("0123456789abcdef", "downloading", 1, 2)
        self.assertEqual((await self.document())["state"], "setting_up")
        old = time.time() - gpu_mod.HEARD_SECONDS - 5
        os.utime(self.sim.folder / "beside.json", (old, old))
        self.assertIsNone((await self.document())["progress"])
        self.sim.beat()                                         # the next helper does not go on with it
        document = await self.document()
        self.assertEqual((document["progress"], document["state"]), (None, "off"))
        self.sim.progress("0123456789abcdef", "downloading", 2, 2)
        self.assertEqual((await self.document())["progress"]["phase"], "downloading")

    async def test_the_last_test(self):
        self.sim.helper = False
        await self.gpu.tick()
        for request, failure, wanted in (("a" * 16, "busy", None), ("b" * 16, "test", False), ("c" * 16, "", True)):
            self.gpu._asked[request] = ("test", {})
            self.sim.progress(request, "failed" if failure else "done", failure=failure)
            document = await self.document()
            self.assertEqual((document["last_test"] or {}).get("ok"), wanted)
        self.assertEqual(set(document["last_test"]), {"ok", "at", "message"})
        texts = [one["text"] for one in (await self.call("GET", "/api/gpu/log"))["entries"]]
        self.assertIn("The test passed", texts)
        self.assertIn("The test did not pass. " + hostgpu.FAILURES["busy"], texts)

    async def test_turning_it_on_replaces_an_old_failed_test(self):
        self.gpu._note_test(False, "No.")
        await self.turn_on()
        await self.call("POST", "/api/gpu/off", {})
        self.assertTrue((await self.document())["last_test"]["ok"])


class RouteTests(G.GpuCase):
    async def test_the_question_has_to_be_answered(self):
        for name, body in TURNS_SOMETHING_ON:
            for confirm in ({}, {"confirm": False}, {"confirm": "yes"}):
                await self.call("POST", "/api/gpu/" + name, {**body, **confirm}, expect=400)

    async def test_only_from_the_address_of_this_computer(self):
        from cybertron.api_util import ApiError
        refusal = ApiError(403, "Open this page with the address Cybertron showed you")
        with mock.patch("cybertron.api_gpu.require_switch_host", side_effect=refusal):
            for name, body in (*TURNS_SOMETHING_ON, ("test", {})):
                await self.call("POST", "/api/gpu/" + name, {"confirm": True, **body}, expect=403)
            await self.call("POST", "/api/gpu/off", {})
            await self.call("POST", "/api/gpu/stop", {})
        self.assertEqual([line for line in self.grid.gpu_requests if not line.startswith("off ")], [])

    async def test_another_offer_than_the_one_that_was_shown(self):
        for name in ("on", "converter"):
            for digest in ("0" * 64, None, 5):
                answer = await self.call("POST", "/api/gpu/" + name, {"confirm": True, "offer_digest": digest}, expect=409)
                self.assertEqual(answer["code"], "gpu_offer_changed")

    async def test_during_an_upgrade(self):
        await self.turn_on()
        document = await self.document()
        with mock.patch.object(self.ctx.updates, "hold", return_value="An upgrade is running."):
            self.gpu.seen.key = None
            self.assertIn("upgrade", self.gpu._why_not_on().message)
        with mock.patch.object(self.ctx.updates, "frozen", return_value=True):
            await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": document["offer_digest"]}, expect=409)
            await self.call("POST", "/api/gpu/resume", {}, expect=409)
            self.assertEqual((await self.call("POST", "/api/gpu/pause", {}))["state"], "paused")
            self.assertEqual((await self.call("POST", "/api/gpu/stop", {}))["state"], "off")
            await self.call("POST", "/api/gpu/off", {})

    async def test_off_takes_any_body(self):
        for body in (b"", b"{", b"null", b"x" * 1000):
            for name in ("off", "stop"):
                answer = await self.client.post("/api/gpu/" + name, data=body, headers=G.M.H)
                self.assertEqual(answer.status, 200)

    async def test_what_is_installed(self):
        digest = (await self.document())["offer_digest"]
        await self.call("POST", "/api/gpu/converter", {"confirm": True, "offer_digest": digest})
        await S.wait_until(lambda: (self.gpu.seen.offer or {}).get("converter_installed") and not self.gpu._setting_up())
        self.sim.step = 0.2
        await self.call("POST", "/api/gpu/models", {"name": "sim-3b-4bit", "add": True, "confirm": True})
        actions = await self.actions()
        self.assertEqual(("gpu.model_add_requested" in actions, "gpu.model_added" in actions), (True, False))      # asked is not done
        self.sim.step = 0.02
        await S.wait_until(lambda: self.gpu.seen.offer["models"][1]["installed"] and not self.gpu._setting_up())
        for name in ("unknown", "../x", ""):
            await self.call("POST", "/api/gpu/models", {"name": name, "add": True, "confirm": True}, expect=404 if name else 400)
        await self.call("POST", "/api/gpu/test", {})
        await S.wait_until(lambda: not self.gpu._setting_up())
        await self.turn_on()
        await self.call("POST", "/api/gpu/remove-install", {"confirm": True})
        await S.wait_until(lambda: not self.gpu.seen.offer["converter_installed"])
        self.assertIsNone(self.sim.key)
        actions = await self.actions()
        for action in ("gpu.converter_requested", "gpu.converter_added", "gpu.model_added", "gpu.test_requested", "gpu.test_passed",
                       "gpu.remove_requested"):
            self.assertIn(action, actions)
        await S.wait_until(lambda: not self.gpu._setting_up())
        self.assertIn("gpu.install_removed", await self.actions())

    async def test_after_a_halt(self):
        await self.turn_on()
        self.sim.cut()
        self.sim.halted = True
        self.sim.publish()
        document = await self.state_is("halted")
        await S.wait_until(lambda: self.ctx.db.get_setting("gpu_was_on") is None)      # that ends the wish, too
        answer = await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": document["offer_digest"]}, expect=409)
        self.assertEqual(answer["code"], "gpu_halted")
        await self.call("POST", "/api/gpu/clear-halt", {"confirm": True})
        await self.state_is("off")
        entry = next(entry for entry in await self.audit() if entry["action"] == "gpu.clear_halt_requested")
        self.assertEqual(entry["actor"], "user")

    async def test_ollama_and_the_workspace(self):
        self.assertEqual(await self.call("GET", "/api/gpu/workspace"), {"models": [], "results": []})
        await self.turn_on()
        self.sim.results["scout"] = [{"id": "mine", "kind": "model", "model": "sim-1b-4bit", "files": [{"name": "a.bin", "bytes": 5}]},
                                     {"id": "half", "kind": "adapter", "model": "sim-1b-4bit", "files": []}]
        works = await self.call("GET", "/api/gpu/workspace")
        self.assertEqual([(one["id"], one["program"], one["program_name"]) for one in works["results"]], [("mine", "scout", "Scout"), ("half", "scout", "Scout")])
        self.assertEqual([one["id"] for one in works["models"]], ["sim-1b-4bit", "mine"])
        body = {"confirm": True, "program": "scout", "name": "my-model"}
        await self.call("POST", "/api/gpu/ollama", {**body, "model": "half"}, expect=404)
        await self.call("POST", "/api/gpu/ollama", {**body, "model": "../x"}, expect=400)
        await self.call("POST", "/api/gpu/ollama", {**body, "model": "mine", "program": "nobody"}, expect=404)
        document = await self.call("POST", "/api/gpu/ollama", {**body, "model": "mine"})
        self.assertEqual(document["jobs"][0]["tool"], "gpu_ollama_add")
        self.assertTrue(self.sim.jobs[0]["approval"].startswith("page-"))

    async def test_the_switch_of_a_program(self):
        for value in (False, False, True):
            program = (await self.call("PUT", self.url, {"host_gpu_tools": value}))["program"]
            self.assertIs(program["host_gpu_tools"], value)
        await self.call("PUT", self.url, {"host_gpu_tools": "yes"}, expect=400)
        entries = [entry["detail"] for entry in await self.audit() if entry["action"] == "program.host_gpu_tools"]
        self.assertEqual(len(entries), 3)       # on (by the test itself), off, on


class OtherDevices(unittest.IsolatedAsyncioTestCase):
    """Nothing was ever heard from a computer around this machine."""

    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(self.h.close)

    async def test_a_plain_reason(self):
        for platform, word in (("linux", "Not available on this device."), ("wsl", "Open the Cybertron app there once, then look here again."), ("lima", "Open the Cybertron app")):
            with mock.patch.object(self.h.ctx.updates, "platform", return_value=platform):
                document = await self.h.call("GET", "/api/gpu")
                self.assertEqual((document["state"], document["can_switch"], document["device"]), ("unavailable", False, None))
                self.assertIn(word, document["reason"])
                for name in ("grid", "VM", "Lima", "socket", "bridge"):
                    self.assertNotIn(name, document["reason"])
        await self.h.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": ""}, expect=409)
        await self.h.call("POST", "/api/gpu/off", {})
        await self.h.call("POST", "/api/gpu/pause", {}, expect=409)
        self.assertEqual(await self.h.call("GET", "/api/gpu/workspace"), {"models": [], "results": []})

    async def test_the_simulation_starts_only_when_asked_for(self):
        self.assertIsNone(self.h.ctx.gpu.simulation)
        with mock.patch.dict(os.environ, CYBERTRON_FAKE_GPU="1"):
            h = await Harness.start(auth_mode="none")
            try:
                self.assertEqual((await h.call("GET", "/api/gpu"))["state"], "off")
            finally:
                await h.close()


if __name__ == "__main__":
    unittest.main()
