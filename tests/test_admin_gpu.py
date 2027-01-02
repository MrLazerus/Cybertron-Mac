"""The admin features (SPEC section 13) together with Use GPU (section 14)."""

from __future__ import annotations

import json
import unittest
from unittest import mock

import gpu_support as G
from admin_link_support import paired
from test_vm_gridctl import load_module
from test_vm_snapshot import SnapshotCase

from cybertron.admin import syslog
from cybertron.admin.snapshots import CHANGES, _step, risk
from cybertron_common import hostgpu

FETCH = "gpu_artifact_fetch"


class TogetherTests(G.GpuCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.admin = self.ctx.admin
        self.ctx.programd.backend.desktop_up = None

    async def rule(self, text):
        return (await self.call("POST", "/api/admin/rules", {"text": text}))["rule"]

    async def verdict(self, tool, **args):
        row = self.ctx.db.one("SELECT * FROM programs WHERE id=?", (self.program["id"],))
        run = {"run_id": 5, "program_id": row["id"], "source": "user", "task": None}
        return (await self.admin.before_tool(row, run, tool, args)).action

    async def test_a_rule_can_ask_about_a_tool_that_otherwise_does_not_ask(self):
        await self.turn_on()
        await self.rule("Ask me before doing anything")
        await self.script(("gpu_capabilities", {}))
        await self.say(wait=False)
        approval = await self.question()
        self.assertEqual((approval["tool"], approval["gpu"]), ("gpu_capabilities", None))
        self.assertTrue(approval["rule"]["text"])
        self.assertEqual((await self.decide(approval, always=True, expect=403))["code"], "always_refused")
        await self.decide(approval)
        await self.quiet()
        self.assertEqual((await self.tools())[-1]["status"], "ok")

    async def test_a_rule_and_the_card_of_a_job_are_one_question(self):
        await self.with_dataset()
        await self.rule("Ask me before doing anything")
        await self.script(("gpu_lora_train", G.TRAIN))
        await self.say(wait=False)
        approval = await self.question()
        self.assertTrue(approval["rule"]["text"])
        self.assertIn("Train a model", approval["gpu"]["title"])
        await self.decide(approval)
        await self.quiet()
        self.assertEqual(len(self.asked_host("submit")), 1)
        row = self.ctx.db.one("SELECT COUNT(*) AS n FROM admin_events WHERE kind='approval' AND detail LIKE '%gpu_lora_train%'")
        self.assertEqual(row["n"], 2, "asked, and answered")

    async def test_a_rule_that_blocks_ends_it_without_a_question(self):
        await self.with_dataset()
        await self.rule("Never read anything in the Taxes folder")
        self.ctx.programd.backend.put(self.program["slug"], self.home + "Taxes/a.jsonl", G.EXAMPLES)
        before = len(self.asked_host("put_dataset"))
        await self.script(("gpu_dataset_upload", {"path": "Taxes/a.jsonl", "name": "other"}))
        await self.say()
        self.assertEqual((await self.tools())[-1]["status"], "denied")
        self.assertEqual(len(self.asked_host("put_dataset")), before)

    async def test_rules_about_files_count_from_the_home_folder(self):
        await self.rule("Never change anything in the Taxes folder")
        backend = self.ctx.programd.backend
        seen, real = [], backend.resolve_paths

        async def resolve(slug, paths):
            seen.extend(paths)
            return await real(slug, paths)
        with mock.patch.object(backend, "resolve_paths", resolve):
            self.assertEqual(await self.verdict(FETCH, artifact="a", file="f", path="Taxes/f"), "block")
            self.assertEqual(await self.verdict(FETCH, artifact="a", file="f", path="Models/f"), "")
        self.assertIn("~/Taxes/f", seen)            # not "Taxes/f", which would count from where the shell is

    async def test_a_phone_can_deny_a_job_but_not_approve_it(self):
        phone, _ = await paired(self)
        await self.with_dataset()
        await self.script(("gpu_lora_train", G.TRAIN))
        await self.say(wait=False)
        await self.question()
        (found,) = (await phone.call("GET", "/v1/alerts"))["approvals"]
        self.assertTrue(found["cut"])
        path = "/v1/approvals/%d" % found["id"]
        answer = await phone.call("POST", path, {"decision": "approve", "nonce": found["nonce"]}, expect=403)
        self.assertEqual(answer["code"], "too_long")
        await phone.call("POST", path, {"decision": "deny", "nonce": found["nonce"]})
        await self.quiet()
        self.assertEqual(self.asked_host("submit"), [])

    async def test_work_that_a_trigger_has_started_gets_no_job(self):
        await self.with_dataset()
        await self.script(("gpu_lora_train", G.TRAIN))
        await self.ctx.runtime.submit(self.program["id"], "Something happened", source="trigger")
        await self.quiet()
        card = (await self.tools())[-1]
        self.assertEqual(card["status"], "error")
        self.assertIn("only a run that the user started", card["result"])
        self.assertEqual(self.asked_host("submit"), [])


class ListTests(unittest.TestCase):
    def test_a_result_that_is_copied_counts_as_a_change_of_files(self):
        self.assertEqual(risk(FETCH, {"path": "a"}), CHANGES)
        self.assertEqual(risk("gpu_job_status", {}), 0)
        plain = mock.Mock(text=lambda text: text)
        self.assertEqual(_step(FETCH, {"path": "Models/a"}, None, plain), "copying a GPU result to Models/a")

    def test_the_log_collector_gets_the_names_of_the_tools(self):
        for name in hostgpu.TOOLS:
            self.assertEqual(syslog._tool(name), name)


class RestoreTests(SnapshotCase):
    def test_a_desktop_that_a_restore_starts_again_gets_its_private_dev(self):
        number = self.create()["id"]
        ctl, order = load_module(self.root), []
        with mock.patch.object(ctl, "unit_state", lambda unit: "active"), \
                mock.patch.object(ctl, "stop_units", lambda slug, **_: order.append("stop")), \
                mock.patch.object(ctl, "ensure_program_dev", lambda slug, fresh=False: order.append("dev, fresh" if fresh else "dev")), \
                mock.patch.object(ctl, "start_units", lambda slug: order.append("start")):
            done = ctl.cmd_snapshot_restore("scout", number, 100, False)
        self.assertEqual(order, ["stop", "dev, fresh", "start"], json.dumps(done))

    def test_use_gpu_that_was_turned_on_meanwhile_does_not_leave_the_restore_unfinished(self):
        number = self.create()["id"]
        ctl, order, marked = load_module(self.root), [], []

        def stop(slug, **_):
            order.append("stop")
            marked.append(True)         # Use GPU is turned on while the program is stopped
        with mock.patch.object(ctl, "unit_state", lambda unit: "active"), mock.patch.object(ctl, "stop_units", stop), \
                mock.patch.object(ctl, "gpu_marked", lambda: bool(marked)), \
                mock.patch.object(ctl, "sudoers_path", lambda slug: self.root), \
                mock.patch.object(ctl, "start_units", lambda slug: order.append("start")):
            done = ctl.cmd_snapshot_restore("scout", number, 100, False)
        self.assertEqual(order, ["stop"], "no desktop with sudo beside the GPU")
        self.assertEqual(done["desktop"], "off_beside_gpu")
        self.assertIsNone(self.ok("snapshot-list", "scout")["unfinished"])


del SnapshotCase        # or its tests are collected here too

if __name__ == "__main__":
    unittest.main()
