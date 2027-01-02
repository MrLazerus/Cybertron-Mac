"""The gpu_* tools in real runs: who gets them, what they do, and what never leaves the program."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gpu_support as G
import test_runtime_support as S

from cybertron import gpu_tools, prompt
from cybertron.gpu import GpuError
from cybertron_common import hostgpu

# Assembled here, so that no file holds something that looks like a real key.
SECRET = "".join(("zq", "-not-a-real-key-", "0123456789abcdef"))


class OfferedTests(G.GpuCase):
    async def names(self):
        await self.script()
        await self.say()
        return {name for name in self.offered() if name.startswith("gpu_")}

    async def test_who_gets_them(self):
        self.assertEqual(await self.names(), {"gpu_capabilities"})          # Use GPU is off
        await self.turn_on()
        usable = set(hostgpu.TOOLS) - {"gpu_convert_gguf"}                  # the converter is not installed
        self.assertEqual(await self.names(), usable)
        system = self.stub.requests[-1]["messages"][0]["content"]
        self.assertIn(prompt.GPU_SECTION, system)
        await self.call("POST", "/api/gpu/pause", {})
        self.assertEqual(await self.names(), usable)
        await self.call("PUT", self.url, {"host_gpu_tools": False})
        self.assertEqual(await self.names(), set())
        self.assertNotIn("gpu_", self.stub.requests[-1]["messages"][0]["content"])

    async def test_a_tool_that_the_two_sides_understand_differently(self):
        await self.turn_on()
        digests = dict(hostgpu.tool_digests(), gpu_fuse="0" * 64)
        with mock.patch.object(hostgpu, "tool_digests", return_value=digests):
            shake = self.sim.handshake()
        self.gpu.shake = shake
        self.assertNotIn("gpu_fuse", {spec["function"]["name"] for spec in self.gpu.tools.offered({"host_gpu_tools": 1})})

    async def test_the_switch_counts_at_the_call(self):
        await self.turn_on()
        state = self.ctx.runtime._state(self.program["id"])
        self.ctx.db.x("UPDATE programs SET host_gpu_tools=NULL")
        for name in hostgpu.TOOLS:
            self.assertIn("switched the GPU tools", self.ctx.runtime._gpu_refused(state, name, "user"))

    async def test_only_what_the_user_has_started_may_ask(self):
        await self.turn_on()
        runtime = self.ctx.runtime
        state = runtime._state(self.program["id"])
        for name in hostgpu.ASKING_TOOLS:
            for source in ("routine", "team", "system"):
                self.assertEqual(runtime._gpu_refused(state, name, source), gpu_tools.NOT_BY_ITSELF)
            state.run_routines = {1}            # a routine that joined a run of the user
            self.assertEqual(runtime._gpu_refused(state, name, "user"), gpu_tools.NOT_BY_ITSELF)
            state.run_routines = set()
            with mock.patch.object(self.ctx.team_messages, "protected", return_value=True):
                self.assertEqual(runtime._gpu_refused(state, name, "user"), gpu_tools.NOT_BY_ITSELF)
        for source in ("routine", "team", "user"):
            self.assertEqual(runtime._gpu_refused(state, "gpu_job_status", source), "")

    async def test_a_routine_is_told_so(self):
        await self.with_dataset()
        await self.script(("gpu_lora_train", G.TRAIN), ("gpu_capabilities", {}))
        routine = (await self.call("POST", self.url + "/routines", {"name": "Nightly", "schedule": "0 4 * * *", "prompt": "train", "enabled": True},
                                   expect=201))["routine"]
        await self.ctx.runtime.run_routine(routine["id"])
        await self.quiet()
        first, second = (await self.tools())[-2:]
        self.assertEqual((first["status"], first["result"]), ("error", gpu_tools.NOT_BY_ITSELF))
        self.assertEqual(second["status"], "ok", second)
        self.assertEqual(self.asked_host("submit"), [])


class WorkTests(G.GpuCase):
    async def test_from_a_dataset_to_a_file(self):
        await self.with_dataset()
        self.assertEqual(self.sim.datasets["scout/mine"]["data"], G.EXAMPLES)
        card = await self.run_tool("gpu_lora_train", G.TRAIN)
        self.assertEqual(card["status"], "ok", card)
        (job,) = self.ctx.db.q("SELECT * FROM gpu_jobs")
        self.assertIn(job["job"], card["result"])
        await S.wait_until(lambda: self.ctx.db.one("SELECT state FROM gpu_jobs")["state"] == "done")
        self.assertEqual(self.gpu.measured("gpu_lora_train", "sim-1b-4bit")["peak_memory_gb"], 4.5)
        await self.script(("gpu_job_status", {"job": job["job"]}), ("gpu_workspace_list", {}), ("gpu_capabilities", {}))
        await self.say()
        status, listing, can = [json.loads(one["result"]) for one in (await self.tools())[-3:]]
        self.assertEqual((status["state"], status["results"][0]["id"]), ("done", "tuned"))
        self.assertEqual((listing["datasets"][0]["lines"], listing["jobs"][0]["id"]), (60, job["job"]))
        self.assertEqual((can["device"]["name"], "lora" in can["can"]), ("Simulated chip", True))
        card = await self.run_tool("gpu_artifact_fetch", {"artifact": "tuned", "file": "result.bin", "path": "models/result.bin"})
        self.assertEqual(card["status"], "ok", card)
        self.assertEqual(self.ctx.programd.backend.files["scout"][self.home + "models/result.bin"][0], b"simulated result\n")
        actions = await self.actions()
        for action in ("gpu.tool_requested", "gpu.dataset_uploaded", "gpu.job_started", "gpu.job_finished", "gpu.result_fetched"):
            self.assertIn(action, actions)
        self.assertEqual([one for one in actions if one.startswith("tool.")], [])      # no entry that holds the arguments

    async def test_in_pieces(self):
        big = b"".join(b'{"text": "%s"}\n' % (b"x" * 1000) for _ in range(2500))         # more than two pieces
        self.ctx.programd.backend.put("scout", self.home + "big.jsonl", big)
        await self.turn_on()
        card = await self.run_tool("gpu_dataset_upload", {"path": "big.jsonl", "name": "big"})
        self.assertEqual(card["status"], "ok", card)
        self.assertEqual(self.sim.datasets["scout/big"]["data"], big)
        self.assertEqual([one["offset"] for one in self.asked_host("put_dataset")], [0, hostgpu.CHUNK, 2 * hostgpu.CHUNK])
        self.sim.results["scout"] = [{"id": "res", "kind": "gguf", "model": "m", "files": [{"name": "f.bin", "bytes": len(big)}]}]
        self.sim.files["scout/res/f.bin"] = big
        fetch = {"artifact": "res", "file": "f.bin", "path": "out.bin"}
        card = await self.run_tool("gpu_artifact_fetch", fetch)
        self.assertEqual(card["status"], "ok", card)
        files = self.ctx.programd.backend.files["scout"]
        self.assertEqual(files[self.home + "out.bin"][0], big)
        # Another file of the same length on the way: what the program had stays.
        answer = self.sim.answer
        self.sim.answer = lambda verb, f, body: (lambda a, b: (dict(a, sha256="0" * 64) if verb == "get_artifact" else a, b))(*answer(verb, f, body))
        files[self.home + "out.bin"] = (b"older", 0)
        card = await self.run_tool("gpu_artifact_fetch", fetch)
        self.assertEqual(card["status"], "error", card)
        self.assertEqual(files[self.home + "out.bin"][0], b"older")

    async def test_the_content_is_kept_nowhere(self):
        self.ctx.programd.backend.put("scout", self.home + "data.jsonl", b'{"text": "a-very-special-sentence"}\n')
        await self.turn_on()
        await self.script(("gpu_dataset_upload", {"path": "data.jsonl", "name": "mine"}))
        await self.say(wait=False)
        approval = await self.question()
        (copy,) = self.gpu.tools.spool.iterdir()
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(copy.parent.stat().st_mode), 0o700)
        # What the program does to its own file now no longer matters.
        self.ctx.programd.backend.put("scout", self.home + "data.jsonl", b'{"text": "something else"}\n')
        await self.decide(approval)
        await self.quiet()
        self.assertEqual(self.sim.datasets["scout/mine"]["data"], b'{"text": "a-very-special-sentence"}\n')
        self.assertNotIn("special-sentence", await self.everything_written())
        self.assertEqual(list(self.gpu.tools.spool.iterdir()), [])

    async def test_the_copy_goes_after_a_no_too(self):
        await self.turn_on()
        card = await self.run_tool("gpu_dataset_upload", {"path": "data.jsonl", "name": "mine"}, "deny")
        self.assertEqual(card["status"], "denied")
        self.assertEqual((list(self.gpu.tools.spool.iterdir()), self.asked_host("put_dataset")), ([], []))
        self.assertIn("gpu.job_denied", await self.actions())
        (self.gpu.tools.spool / "left").write_text("x")
        self.gpu.tools.clear_spool()                    # at the start of the server
        self.assertFalse(self.gpu.tools.spool.exists())

    async def test_jobs_of_others(self):
        await self.with_dataset()
        await self.run_tool("gpu_lora_train", G.TRAIN)
        (job,) = self.ctx.db.q("SELECT * FROM gpu_jobs")
        await S.wait_until(lambda: self.sim.jobs[0]["state"] == "done")
        other = await self.make_program("Other")
        await self.call("PUT", "/api/programs/%d" % other["id"], {"host_gpu_tools": True})
        again = dict(self.ctx.db.one("SELECT * FROM programs WHERE id=?", (self.program["id"],)), created_at="later")      # the same name, later
        own = await self.gpu.workspace(self.ctx.db.one("SELECT * FROM programs WHERE id=?", (self.program["id"],)))
        self.assertEqual([[one["id"] for one in own[key]] for key in ("datasets", "results")], [["mine"], ["tuned"]])
        works = await self.gpu.workspace(again)
        self.assertEqual((works["datasets"], works["results"], len(works["models"])), ([], [], 1))
        for program in (self.ctx.db.one("SELECT * FROM programs WHERE id=?", (other["id"],)), again):
            for tool in ("gpu_job_status", "gpu_job_cancel"):
                result = await self.gpu.tools.execute(program, tool, {"job": job["job"]})
                self.assertEqual((result["ok"], result["text"]), (False, "You have no such job."))

    async def test_cancel(self):
        await self.with_dataset()
        self.sim.step = 5
        await self.run_tool("gpu_lora_train", G.TRAIN)
        (job,) = self.ctx.db.q("SELECT * FROM gpu_jobs")
        card = await self.run_tool("gpu_job_cancel", {"job": job["job"]}, decision=None)
        self.assertEqual((card["status"], card["result"]), ("ok", "The job %s is cancelled." % job["job"]))
        await S.wait_until(lambda: self.ctx.db.one("SELECT state FROM gpu_jobs")["state"] == "cancelled")


class StoredSecretsTests(G.GpuCase):
    """What a program may use must not get into a model, or into the records of the computer."""

    UPLOAD = {"path": "data.jsonl", "name": "mine"}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.turn_on()

    async def has(self, value, **more):
        await self.call("PUT", self.url + "/resources", {"resources": [dict(
            {"name": "Service", "kind": "api", "location": "https://service.example", "notes": "", "env": {"SERVICE_KEY": value}}, **more)]})

    def holds(self, text):
        self.ctx.programd.backend.put("scout", self.home + "data.jsonl", b'{"text": "see %s"}\n' % text.encode())

    async def ask(self, **arguments):
        row = self.ctx.db.one("SELECT * FROM programs WHERE id=?", (self.program["id"],))
        try:
            return await self.gpu.tools.prepare(row, "gpu_dataset_upload", dict(self.UPLOAD, **arguments))
        finally:
            self.gpu.tools.discard(row["id"])

    async def test_an_encrypted_one_is_found(self):
        await self.has(SECRET)
        self.assertNotIn(SECRET, json.dumps(self.ctx.db.raw("SELECT env FROM resources"), default=str))
        self.holds(SECRET)
        with self.assertRaisesRegex(GpuError, "contains the secret SERVICE_KEY"):
            await self.ask()

    async def test_nothing_is_taken_while_they_are_locked(self):
        """The program can still have the value in a file. Without this it would go into the model, and nobody was told."""
        await self.has(SECRET)
        self.holds(SECRET)
        await self.ctx.secrets.close()
        self.ctx.db.vault._set("locked", "x")
        with self.assertRaisesRegex(GpuError, "locked, so the file cannot be checked"):
            await self.ask()
        self.assertEqual((list(self.gpu.tools.spool.iterdir()), self.asked_host("put_dataset")), ([], []))

    async def test_guesses_at_one_that_the_program_does_not_get(self):
        short = SECRET[:12]
        self.holds(short)
        await self.has(short, delivery="server")
        self.assertEqual((await self.ask()).extra["lines"], 1)          # says nothing about whether it is right
        await self.has(short, delivery="program")
        with self.assertRaisesRegex(GpuError, "SERVICE_KEY"):
            await self.ask()
        self.holds(SECRET)
        await self.has(SECRET, delivery="server")
        with self.assertRaisesRegex(GpuError, "SERVICE_KEY"):
            await self.ask()

    async def test_not_in_the_name_of_a_result(self):
        await self.has(SECRET)
        self.holds("nothing")
        with self.assertRaisesRegex(GpuError, "The name contains a stored secret") as caught:
            await self.ask(name=SECRET)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertEqual((await self.ask()).extra["lines"], 1)
        await self.call("PUT", self.url + "/resources", {"resources": [
            {"name": "Shop", "kind": "database", "location": "db", "notes": "", "env": {"DB_NAME": "customers"}}]})
        self.assertEqual((await self.ask(name="customers-v1")).extra["lines"], 1)       # a word, and not a secret

    async def test_the_status_line_is_cut_after_the_secret_was_taken_out(self):
        await self.has(SECRET)
        seen = []
        set_status = self.ctx.runtime._set_status

        async def watch(state, phase, detail=""):
            await set_status(state, phase, detail)
            seen.append(state.detail)
        self.ctx.runtime._set_status = watch
        for size in range(40, 90, 7):           # the cut falls into the secret in some of them
            await self.run_tool("gpu_dataset_upload", {"path": "d" * size + SECRET + ".jsonl", "name": "mine"}, decision=None)
        self.assertTrue(any("d" * 30 in one for one in seen), seen)
        self.assertEqual([one for one in seen if SECRET[:6] in one], [])


class DatasetTests(unittest.TestCase):
    def check(self, data: bytes, known=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.jsonl"
            path.write_bytes(data)
            return gpu_tools.check_dataset(path, len(data), known or {})

    def test_good_ones(self):
        self.assertEqual(self.check(b'{"text": "a"}\n{"text": "b"}'), 2)
        self.assertEqual(self.check(b'{"prompt": "a", "completion": "b"}\n'), 1)
        self.assertEqual(self.check(b'{"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]}\n'), 1)

    def test_bad_ones(self):
        long = hostgpu.LIMITS["dataset_line_kb"] * 1024
        for data, word in ((b"", "empty"), (b"\n\n", "Line 1"), (b'{"text": "a"}\n\n{"text": "b"}', "Line 2"), (b'{"text": ""}', "Line 1"),
                           (b'{"messages": [{"role": "robot", "content": "a"}, {"role": "assistant", "content": "b"}]}', "Line 1"), (b"[]\n", "Line 1"), (b'{"text": 1}', "Line 1"),
                           (b'{"text": "a"}\n{"text": ', "Line 2"), (b'{"text": "a"}\n{"prompt": "a", "completion": "b"}', "another form"),
                           (b'{"messages": []}', "Line 1"), (b'\xff\xfe', "Line 1"), (b"[" * 50000, "Line 1"),
                           (b'{"text": "' + b"x" * long + b'"}', "longer than")):
            with self.subTest(data[:40]), self.assertRaisesRegex(GpuError, word):
                self.check(data)
        with mock.patch.dict(hostgpu.LIMITS, dataset_lines=2), self.assertRaisesRegex(GpuError, "more than 2 lines"):
            self.check(b'{"text": "a"}\n' * 3)

    def test_secrets(self):
        hidden = "".join("\\u%04x" % ord(c) for c in SECRET)
        for text in (SECRET, hidden):
            with self.assertRaises(GpuError) as caught:
                self.check(('{"text": "fine"}\n{"text": "see %s"}\n' % text).encode(), {SECRET: "SERVICE_KEY"})
            self.assertIn("SERVICE_KEY", str(caught.exception))
            self.assertNotIn(SECRET, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
