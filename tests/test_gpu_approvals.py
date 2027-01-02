"""The owner is asked every single time, and a yes counts only for exactly what was asked."""

from __future__ import annotations

import json
import unittest

import gpu_support as G
import test_runtime_support as S

from cybertron import runtime as runtime_mod
from cybertron.gpu import GpuError
from cybertron_common import hostgpu


class AlwaysAsks(unittest.TestCase):
    def test_no_setting_answers_for_the_owner(self):
        for name in hostgpu.ASKING_TOOLS:
            for mode in ("auto", "ask", None, "anything"):
                for allowed in ("[]", json.dumps([name]), json.dumps(list(hostgpu.TOOLS)), None):
                    self.assertTrue(runtime_mod.needs_approval({"approval_mode": mode, "allowed_tools": allowed}, name, {}), name)
        for name in hostgpu.FREE_TOOLS:
            self.assertFalse(runtime_mod.needs_approval({"approval_mode": "ask", "allowed_tools": "[]"}, name, {}), name)


class ApprovalTests(G.GpuCase):
    async def waiting_job(self):
        await self.with_dataset()
        await self.script(("gpu_lora_train", G.TRAIN))
        await self.say(wait=False)
        return await self.question()

    async def nothing_ran(self, word, status="denied"):
        await self.quiet()
        card = (await self.tools())[-1]
        self.assertEqual(card["status"], status, card)
        self.assertIn(word, card["result"])
        self.assertEqual(self.asked_host("submit"), [])

    async def test_the_card_says_what_it_is_about(self):
        approval = await self.waiting_job()                 # the program works without approvals otherwise
        card = approval["gpu"]
        self.assertEqual(card["title"], "Train a model on the GPU of this Mac")
        self.assertIn(["Model", "sim-1b-4bit"], card["facts"])
        self.assertEqual(card["details"]["fingerprint"], self.gpu.digest(
            self.ctx.db.one("SELECT * FROM programs"), "gpu_lora_train", hostgpu.check_arguments("gpu_lora_train", G.TRAIN)))
        self.assertGreater(card["minutes"], 0)
        self.assertGreater(card["memory_gb"], 0)
        await self.decide(approval)
        await self.quiet()
        (sent,) = self.asked_host("submit")
        self.assertEqual(sent["digest"], card["details"]["fingerprint"])
        self.assertEqual((await self.messages())[-2]["tool"]["gpu"], card)     # the chat shows it later, too

    async def test_always_is_refused_and_the_question_stays(self):
        approval = await self.waiting_job()
        answer = await self.decide(approval, always=True, expect=403)
        self.assertEqual(answer["code"], "always_refused")
        self.assertEqual((await self.question())["id"], approval["id"])
        self.assertEqual((await self.call("GET", self.url))["program"]["allowed_tools"], [])
        await self.decide(approval, "deny")
        await self.nothing_ran("Denied")

    async def test_the_list_of_allowed_tools_takes_none(self):
        for name in hostgpu.TOOLS:
            await self.call("PUT", self.url, {"allowed_tools": ["shell_exec", name]}, expect=400)

    async def test_each_of_these_ends_the_question(self):
        async def off():
            await self.call("POST", "/api/gpu/off", {})

        async def stop():
            await self.call("POST", "/api/gpu/stop", {})

        async def halt():
            self.sim.halted = True

        async def relink():
            self.sim.session = "s-another"

        async def switch():
            await self.call("PUT", self.url, {"host_gpu_tools": False})

        async def sudo():
            await self.call("PUT", self.url, {"allow_sudo": True})

        approval = await self.waiting_job()
        for event in (relink, halt, off, stop, switch, sudo):
            with self.subTest(event.__name__):
                await event()
                await self.nothing_ran("expired")
                row = self.ctx.db.one("SELECT status FROM approvals WHERE id=?", (approval["id"],))
                self.assertEqual(row["status"], "expired")
                await self.decide(approval, expect=409)
                if event is sudo:
                    break
                self.sim.halted = False
                self.sim.publish()
                await self.call("PUT", self.url, {"host_gpu_tools": True})
                if self.sim.key is None:
                    await self.turn_on()
                await S.wait_until(lambda: self.gpu.linked and self.gpu.shake["state"] == "on")
                await self.script(("gpu_lora_train", G.TRAIN))
                await self.say(wait=False)
                approval = await self.question()

    async def test_the_kill_switch_ends_the_question(self):
        approval = await self.waiting_job()
        await self.call("POST", "/api/kill", {"on": True})
        self.assertEqual(self.ctx.db.one("SELECT status FROM approvals WHERE id=?", (approval["id"],))["status"], "expired")
        self.assertEqual(self.asked_host("submit"), [])

    async def test_the_digest_is_made_again_after_the_yes(self):
        approval = await self.waiting_job()
        self.gpu.shake["device"]["name"] = "Another chip"       # as if something on which it depends had changed
        self.gpu._take_state = lambda answer: None              # and no look at the service puts it back
        await self.decide(approval)
        await self.nothing_ran("Something has changed", "error")

    async def test_other_arguments_than_those_that_were_shown(self):
        await self.with_dataset()
        program = self.ctx.db.one("SELECT * FROM programs")
        await self.gpu.tools.prepare(program, "gpu_lora_train", G.TRAIN)
        for other in ({**G.TRAIN, "iters": 41}, {**G.TRAIN, "name": "other"}):
            result = await self.gpu.tools.execute(program, "gpu_lora_train", other, 1)
            self.assertEqual((result["ok"], "Something has changed" in result["text"]), (False, True))
        result = await self.gpu.tools.execute(program, "gpu_fuse", {"model": "sim-1b-4bit", "adapter": "a", "name": "n"}, 1)
        self.assertFalse(result["ok"])
        result = await self.gpu.tools.execute(dict(program, created_at="later"), "gpu_lora_train", G.TRAIN, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(self.asked_host("submit"), [])
        self.assertTrue((await self.gpu.tools.execute(program, "gpu_lora_train", G.TRAIN, 1))["ok"])

    async def test_without_a_question_nothing_runs(self):
        await self.with_dataset()
        program = self.ctx.db.one("SELECT * FROM programs")
        for name, args in (("gpu_lora_train", G.TRAIN), ("gpu_dataset_upload", {"path": "data.jsonl", "name": "b"})):
            self.assertFalse((await self.gpu.tools.execute(program, name, args, 1))["ok"])
        self.assertEqual(self.asked_host("submit"), [])

    async def test_every_approval_has_an_id_of_its_own(self):
        """Numbers start again after the chat was cleared, and the service takes each approval once."""
        await self.with_dataset()
        for name in ("one", "two"):
            card = await self.run_tool("gpu_lora_train", {**G.TRAIN, "name": name})
            self.assertEqual(card["status"], "ok", card)
            await self.call("POST", self.url + "/reset", {})
        approvals = [one["approval"] for one in self.asked_host("submit")]
        self.assertEqual(len(set(approvals)), 2)

    async def test_what_would_fail_is_not_asked(self):
        await self.with_dataset()
        self.sim.datasets["scout/few"] = {"data": G.EXAMPLES[:22], "size": 22}
        self.sim.results["scout"] = [{"id": name, "kind": kind, "model": "sim-1b-4bit", "bits": bits, "fused": fused, "files": []} for name, kind, bits, fused in (
            ("taken", "adapter", 0, False), ("file", "gguf", 0, True), ("small", "model", 4, True), ("raw", "model", 16, False))]
        self.ctx.programd.backend.put("scout", self.home + "blank.jsonl", b'{"text": "a"}\n\n{"text": "b"}\n')
        for tool, args, word in (
                ("gpu_lora_train", {**G.TRAIN, "model": "unknown"}, "no such model"),
                ("gpu_lora_train", {**G.TRAIN, "dataset": "unknown"}, "no dataset"),
                ("gpu_lora_train", {**G.TRAIN, "iters": 999999}, "between"),
                ("gpu_lora_train", {**G.TRAIN, "unit": "1"}, "do not manage a unit"),
                ("gpu_lora_train", {**G.TRAIN, "command": "x"}, "does not take"),
                ("gpu_fuse", {"model": "sim-1b-4bit", "adapter": "unknown", "name": "x"}, "no adapter"),
                ("gpu_ollama_add", {"model": "sim-1b-4bit", "name": "x"}, "finished model of your own"),
                ("gpu_ollama_add", {"model": "raw", "name": "x"}, "finished model of your own"),
                ("gpu_ollama_add", {"model": "small", "name": "x"}, "gpu_convert_gguf first"),
                ("gpu_quantize", {"model": "sim-1b-4bit", "bits": 4, "name": "x"}, "smaller already"),
                ("gpu_lora_train", {**G.TRAIN, "model": "file"}, "GGUF"),
                ("gpu_lora_train", {**G.TRAIN, "name": "taken"}, "already something called"),
                ("gpu_lora_train", {**G.TRAIN, "dataset": "few", "batch_size": 4}, "too few examples"),
                ("gpu_dataset_upload", {"path": "blank.jsonl", "name": "x"}, "Line 2"),
                ("gpu_artifact_fetch", {"artifact": "unknown", "file": "x", "path": "x"}, "no such result"),
                ("gpu_dataset_upload", {"path": "../../etc/passwd", "name": "x"}, "inside your home folder"),
                ("gpu_dataset_upload", {"path": "missing.jsonl", "name": "x"}, "could not be read")):
            with self.subTest(tool=tool, args=args):
                card = await self.run_tool(tool, args, decision=None)
                self.assertEqual(card["status"], "error", card)
                self.assertIn(word, card["result"])
        self.assertEqual(self.ctx.db.q("SELECT * FROM approvals WHERE tool != 'gpu_dataset_upload'"), [])

    async def test_too_big_and_too_many(self):
        await self.with_dataset()
        program = self.ctx.db.one("SELECT * FROM programs")
        self.sim.offer["models"][0]["billions"] = 70
        with self.assertRaisesRegex(GpuError, "GB of memory"):
            await self.gpu.tools.prepare(program, "gpu_lora_train", G.TRAIN)
        self.sim.offer["models"][0]["billions"] = 1
        self.gpu._task.cancel()                     # it would put back what follows
        nothing = ("gpu_lora_train", G.TRAIN, {"models": [], "datasets": [], "results": []}, {}, "scout")
        job = {"state": "queued", "program": "scout", "name": "tuned", "tool": "gpu_lora_train"}
        for jobs, usage, free, word in (
                ([job] * 3, {}, 200, "Too many jobs"), ([job], {}, 200, "makes a result called"), ([], {"jobs_today": 999}, 200, "last 24 hours"),
                ([], {"gpu_seconds_today": 10 ** 6}, 200, "last 24 hours"), ([], {"workspace_bytes": 10 ** 15}, 200, "is full"), ([], {}, 2, "free space"),
                ([{**job, "program": "other"}], {}, 200, "no such model")):
            with self.subTest(word):
                self.gpu.jobs, self.gpu.usage = jobs, usage
                self.gpu.seen.beside["free_gb"] = free
                with self.assertRaisesRegex(GpuError, word):
                    self.gpu.tools._job_facts(*nothing)
        self.gpu.jobs = []


if __name__ == "__main__":
    unittest.main()
