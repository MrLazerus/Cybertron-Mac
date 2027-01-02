"""Snapshots: when one is taken, going back, and how the two keep out of each other's way (SPEC section 13.3)."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from admin_runtime_support import RuntimeCase, tool_call, wait_until

from cybertron.admin.snapshots import CHANGES, DESTROYS, risk

HOME = "/home/program-scout"
DONE = dict(content="done")


def step(name, **args):
    return dict(tool_calls=[tool_call(name, args)])


class RiskTests(unittest.TestCase):
    def test_what_counts_as_risky(self):
        shell = lambda command: risk("shell_exec", {"command": command})        # noqa: E731
        self.assertEqual(shell("ls -la"), 0)
        self.assertEqual(shell("mkdir -p a/b"), CHANGES)
        self.assertEqual(shell("rm -rf a"), DESTROYS)
        self.assertEqual(shell("python3 tidy.py"), DESTROYS)
        self.assertEqual(shell("rm -rf $X"), DESTROYS)
        self.assertEqual(risk("file_write", {}), CHANGES)
        self.assertEqual(risk("file_read", {}), 0)
        self.assertEqual(risk("mcp__x__y", {}, object()), DESTROYS)


class SnapshotCase(RuntimeCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.call("PUT", self.url, {"approval_mode": "auto"})
        self.root = "/api/admin/snapshots/%d" % self.pid
        self.vm = self.ctx.gridctl.backend

    async def listed(self):
        return (await self.call("GET", self.root))["snapshots"]

    async def restored(self):
        await wait_until(lambda: self.pid not in self.admin.snapshots._restoring, 10)
        return (await self.call("GET", self.root))["result"]

    def text(self, path):
        entry = self.grid.files["scout"].get(HOME + "/" + path)
        return entry[0].decode() if entry else None


class AutomaticTests(SnapshotCase):
    async def test_before_the_first_risky_step_of_a_run(self):
        self.grid.put("scout", HOME + "/a.txt", b"old")
        await self.say("go", step("file_read", path="a.txt"), step("file_write", path="a.txt", content="new"),
                       step("file_write", path="b.txt", content="more"), DONE)
        await self.quiet()
        snaps = await self.listed()
        self.assertEqual(len(snaps), 1)
        self.assertEqual((snaps[0]["kind"], snaps[0]["why"]), ("auto", "Before: writing a.txt"))
        self.assertEqual(self.text("a.txt"), "new")
        events = (await self.last_run())["events"]
        kinds = [e["kind"] for e in events]
        self.assertLess(kinds.index("snapshot"), kinds.index("file"))
        self.assertIn("Snapshot made", next(e["title"] for e in events if e["kind"] == "snapshot"))
        await self.call("POST", "%s/%s/restore" % (self.root, snaps[0]["id"]), {}, expect=202)
        self.assertTrue((await self.restored())["ok"])
        self.assertEqual((self.text("a.txt"), self.text("b.txt")), ("old", None))

    async def test_nothing_for_harmless_steps_or_when_switched_off(self):
        await self.say("go", step("shell_exec", command="ls"), DONE)
        await self.quiet()
        self.assertEqual(await self.listed(), [])
        await self.call("PUT", "/api/admin/snapshots/settings", {"auto": False})
        await self.say("go", step("file_write", path="a.txt", content="new"), DONE)
        await self.quiet()
        self.assertEqual(await self.listed(), [])

    async def test_a_failure_is_said_once_and_the_work_goes_on(self):
        self.vm.fail["snapshot-create"] = "the disk of the grid is almost full"
        await self.say("go", step("file_write", path="a.txt", content="1"), step("shell_exec", command="rm a.txt"), DONE)
        await self.quiet()
        rows = self.ctx.db.q("SELECT content FROM messages WHERE kind='notice'")
        self.assertEqual([r["content"] for r in rows], [
            "No automatic snapshot was made before this step: the disk of the grid is almost full. What the program does now cannot be undone with one tap."])
        self.assertEqual(self.ran(), ["file_write", "shell_exec"])

    async def test_again_before_something_that_destroys_after_a_while(self):
        from cybertron.admin import snapshots
        old, snapshots.AGAIN_AFTER_S = snapshots.AGAIN_AFTER_S, 0
        try:
            await self.say("go", step("file_write", path="a.txt", content="1"), step("shell_exec", command="rm a.txt"), DONE)
            await self.quiet()
        finally:
            snapshots.AGAIN_AFTER_S = old
        self.assertEqual(len(await self.listed()), 2)

    async def test_a_secret_in_a_command_is_not_kept_in_the_reason(self):
        key = "s" + "k-" + "x" * 30
        await self.say("go", step("shell_exec", command="rm a && echo " + key), DONE)
        await self.quiet()
        self.assertNotIn(key, (await self.listed())[0]["why"])


class GoingBackTests(SnapshotCase):
    async def make(self, name="mine"):
        return (await self.call("POST", self.root, {"name": name}, expect=201))["snapshot"]["id"]

    async def test_back_and_forth(self):
        self.grid.put("scout", HOME + "/a.txt", b"old")
        number = await self.make()
        self.grid.put("scout", HOME + "/a.txt", b"new")
        self.grid.put("scout", HOME + "/c.txt", b"c")
        diff = await self.call("GET", "%s/%s/changes" % (self.root, number))
        self.assertEqual((diff["changed_files"], diff["gone_files"], diff["working"]), (["a.txt"], ["c.txt"], False))
        await self.call("POST", "%s/%s/restore" % (self.root, number), {}, expect=202)
        result = await self.restored()
        self.assertEqual(self.text("a.txt"), "old")
        await self.call("POST", "%s/%s/restore" % (self.root, result["safety"]), {}, expect=202)
        await self.restored()
        self.assertEqual((self.text("a.txt"), self.text("c.txt")), ("new", "c"))
        history = [r["msg"] for r in self.ctx.db.q("SELECT msg FROM history WHERE program_id=?", (self.pid,))]
        self.assertEqual(sum("put the files in your home folder back" in m for m in history), 2)
        audit = [r["action"] for r in self.ctx.db.q("SELECT action FROM audit")]
        for action in ("snapshots.made", "snapshots.restore", "snapshots.restored"):
            self.assertIn(action, audit)

    async def test_not_while_it_works_unless_it_is_stopped(self):
        number = await self.make()
        await self.call("PUT", self.url, {"approval_mode": "ask"})
        await self.say("go", step("file_write", path="a.txt", content="1"))
        await self.pending()
        answer = await self.call("POST", "%s/%s/restore" % (self.root, number), {}, expect=409)
        self.assertEqual(answer["code"], "working")
        self.assertTrue((await self.call("GET", "%s/%s/changes" % (self.root, number)))["working"])
        await self.call("POST", "%s/%s/restore" % (self.root, number), {"stop": True}, expect=202)
        self.assertTrue((await self.restored())["ok"])
        self.assertFalse(self.ctx.runtime.is_working(self.pid))
        self.assertEqual(self.ran(), [])

    async def test_a_run_that_starts_meanwhile_waits(self):
        number = await self.make()
        gate, real = asyncio.Event(), self.vm.run

        async def slow(cmd, args, stdin):
            if cmd == "snapshot-restore":
                await gate.wait()
            return await real(cmd, args, stdin)
        self.vm.run = slow
        await self.call("POST", "%s/%s/restore" % (self.root, number), {}, expect=202)
        await self.call("POST", "%s/%s/restore" % (self.root, number), {}, expect=409)
        await self.call("POST", self.root, {}, expect=409)
        self.assertTrue((await self.call("GET", self.root))["restoring"])
        await asyncio.sleep(0.1)
        asked = len(self.stub.requests)
        await self.say("go", DONE)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.stub.requests), asked, "nothing was asked of the model yet")
        gate.set()
        await self.quiet()
        self.assertGreater(len(self.stub.requests), asked)

    async def test_a_failure_is_told_and_the_program_can_work_again(self):
        number = await self.make()
        self.vm.fail["snapshot-restore"] = "a part of this snapshot is damaged; nothing was changed"
        await self.call("POST", "%s/%s/restore" % (self.root, number), {}, expect=202)
        result = await self.restored()
        self.assertEqual((result["ok"], result["text"]), (False, "The files could not be put back: a part of this snapshot is damaged; nothing was changed."))
        await self.say("go", DONE)
        await self.quiet()

    async def test_a_desktop_that_stays_off_beside_the_gpu_is_said(self):
        number, real = await self.make(), self.ctx.gridctl.run

        async def run(command, *args, **kw):
            done = await real(command, *args, **kw)
            return {**done, "desktop": "off_beside_gpu"} if command == "snapshot-restore" else done
        with mock.patch.object(self.ctx.gridctl, "run", run):
            await self.call("POST", "%s/%s/restore" % (self.root, number), {}, expect=202)
            result = await self.restored()
        self.assertTrue(result["ok"])
        self.assertIn("The desktop stays off, because Use GPU is on", result["text"])

    async def test_an_interrupted_one_is_finished_at_the_start(self):
        number = await self.make()
        real = self.vm.run

        async def run(cmd, args, stdin):
            found = await real(cmd, args, stdin)
            return {**found, "unfinished": number} if cmd == "snapshot-list" else found
        self.vm.run = run
        task = asyncio.ensure_future(self.admin.snapshots._finish_interrupted())
        self.addCleanup(task.cancel)
        await wait_until(lambda: any(call[0] == "snapshot-restore" for call in self.vm.calls), 5)

    async def test_no_work_with_a_mixture_of_files(self):
        number = await self.make()
        real, broken = self.vm.run, [True]

        async def run(cmd, args, stdin):
            found = await real(cmd, args, stdin)
            return {**found, "unfinished": number} if cmd == "snapshot-list" and broken[0] else found
        self.vm.run = run
        self.vm.fail["snapshot-restore"] = "the files could not be worked on to the end"
        await self.call("POST", "%s/%s/restore" % (self.root, number), {}, expect=202)
        self.assertFalse((await self.restored())["ok"])
        asked = len(self.stub.requests)
        await self.say("go", step("file_write", path="a.txt", content="1"), DONE)
        await self.quiet()
        self.assertEqual((len(self.stub.requests), self.ran()), (asked, []))
        self.assertEqual(self.ctx.db.one("SELECT status FROM runs ORDER BY id DESC LIMIT 1")["status"], "error")
        del self.vm.fail["snapshot-restore"]
        broken[0] = False
        await self.say("go", DONE)                  # the next run finishes it first
        await self.quiet()
        self.assertGreater(len(self.stub.requests), asked)
        self.assertEqual(self.admin.snapshots._unfinished, {})

    async def test_no_work_while_nobody_knows(self):
        number = await self.make()
        self.vm.fail["snapshot-restore"] = self.vm.fail["snapshot-list"] = "another snapshot of this program is still being made"
        self.admin.snapshots._begin(self.ctx.db.one("SELECT * FROM programs WHERE id=?", (self.pid,)), number, "")
        await wait_until(lambda: self.pid not in self.admin.snapshots._restoring, 10)
        asked = len(self.stub.requests)
        await self.say("go", DONE)
        await self.quiet()
        self.assertEqual(len(self.stub.requests), asked)
        self.vm.fail.clear()
        await self.say("go", DONE)
        await self.quiet()
        self.assertGreater(len(self.stub.requests), asked)

    async def test_work_that_arrives_while_it_stops_does_not_count(self):
        number = await self.make()
        await self.call("PUT", self.url, {"approval_mode": "ask"})
        await self.say("go", step("file_write", path="a.txt", content="1"))
        await self.pending()
        real = self.ctx.runtime.stop

        async def stop(pid):
            await real(pid)
            await self.say("more", DONE)            # and its run waits for the restore
            await wait_until(lambda: pid in self.admin.snapshots._parked, 5)
        self.ctx.runtime.stop = stop
        await self.call("POST", "%s/%s/restore" % (self.root, number), {"stop": True}, expect=202)
        self.assertTrue((await self.restored())["ok"])
        await self.quiet()

    async def test_without_keeping(self):
        self.grid.put("scout", HOME + "/a.txt", b"old")
        number = await self.make()
        self.grid.put("scout", HOME + "/a.txt", b"new")
        await self.call("POST", "%s/%s/restore" % (self.root, number), {"keep": False}, expect=202)
        self.assertEqual(((await self.restored())["safety"], self.text("a.txt")), (None, "old"))
        self.assertEqual(len(await self.listed()), 1)

    async def test_gone_or_wrong(self):
        gone = "20270101-000000-0000"
        await self.call("POST", "%s/%s/restore" % (self.root, gone), {}, expect=404)
        await self.call("GET", "%s/%s/changes" % (self.root, gone), expect=502)
        await self.call("GET", "/api/admin/snapshots/999", expect=404)
        number = await self.make()
        await self.call("DELETE", "%s/%s" % (self.root, number))
        self.assertEqual(await self.listed(), [])

    async def test_not_during_an_upgrade(self):
        number = await self.make()
        self.ctx.updates.hold = lambda: "An upgrade is waiting."
        await self.call("POST", "%s/%s/restore" % (self.root, number), {}, expect=409)


class SettingsTests(SnapshotCase):
    async def test_settings(self):
        data = await self.call("GET", "/api/admin/snapshots")
        self.assertEqual(data["settings"], {"auto": True, "max_mb": 2048})
        self.assertEqual(data["programs"][0]["count"], 0)
        await self.call("PUT", "/api/admin/snapshots/settings", {"max_mb": 1}, expect=400)
        await self.call("PUT", "/api/admin/snapshots/settings", {"auto": "no"}, expect=400)
        await self.call("PUT", "/api/admin/snapshots/settings", {"max_mb": 500})
        self.assertEqual(self.admin.snapshots.settings(), {"auto": True, "max_mb": 500})
        for broken in ("[]", "{", '{"auto": 3, "max_mb": "x"}'):
            self.ctx.db.set_setting("admin_snapshots", broken)
            self.assertEqual(self.admin.snapshots.settings(), {"auto": True, "max_mb": 2048})


if __name__ == "__main__":
    unittest.main()
