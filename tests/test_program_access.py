"""What a program may do, and what happens when a change of it goes wrong half-way (programs.py,
api_resources.py): a command that ends after its timeout, a program that is deleted meanwhile, a
program that could not be created, and grants that go together with the server they were for."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import H, Harness  # noqa: E402

from cybertron import api_resources, api_util, teams  # noqa: E402
from cybertron.gridctl import GridctlError  # noqa: E402
from cybertron_common import localnet  # noqa: E402

SERVER = {"name": "Files", "kind": "mcp", "mcp": {"transport": "http", "url": "http://127.0.0.1:9/mcp",
                                                  "headers": {"Authorization": "Bearer hush"}}}


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(self.h.close)
        self.db, self.call, self.programs = self.h.ctx.db, self.h.call, self.h.ctx.programs
        await self.h.make_provider()
        self.scout = (await self.h.make_program("Scout"))["id"]
        self.path = f"/api/programs/{self.scout}"

    def row(self):
        return self.db.one("SELECT * FROM programs WHERE id=?", (self.scout,))

    def access(self):
        row = self.row()
        return row["allow_sudo"], row["allow_internet"], row["local_network"]

    def audit(self, action):
        return [json.loads(e["detail"]) for e in self.h.ctx.audit.entries(500) if e["action"] == action]

    def patch_grid(self, run):
        """``run(real, cmd, args, stdin)`` instead of the fake gridctl."""
        backend = self.h.ctx.gridctl.backend
        real = backend.run
        patch = mock.patch.object(backend, "run", lambda cmd, args, stdin: run(real, cmd, args, stdin))
        patch.start()
        self.addCleanup(patch.stop)


class WhatTheVmSaysTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.h.ctx.gridctl.fake = False             # the periodic check is skipped for the in-memory fake
        self.vm = {"sudo": "off", "internet": "on", "localnet": [], "firewall": "ok"}
        self.asked = []

        async def run(real, cmd, args, stdin):
            out = await real(cmd, args, stdin)
            if cmd == "program-status" and args[0] == "scout":
                self.asked.append(args[0])
                out = {**out, **self.vm}
            return out
        self.patch_grid(run)

    async def look(self, again=True):
        if again:
            self.programs._fw_checked.clear()       # as if a minute had passed
        with self.assertNoLogs("cybertron.programs", "ERROR"):
            await self.programs.refresh("scout", force=True)
            await asyncio.sleep(0)                  # refresh() hides an error of the look itself; the log has it

    async def test_a_command_that_ends_after_its_timeout(self):
        """The server gave up waiting, and gridctl, which runs as root, went on."""
        await self.look()
        backend = self.h.ctx.gridctl.backend
        backend.fail["program-sudo"] = "timed out after 120 s"
        await self.call("PUT", self.path, {"allow_sudo": True}, expect=502)
        backend.fail.clear()
        self.assertEqual(self.access(), (0, 1, None))
        self.vm["sudo"] = "on"
        sub = self.h.ctx.events.subscribe()
        await self.look(again=False)                # the next look asks at once, not within a minute
        self.assertEqual(self.access(), (1, 1, None))
        frames = b"".join(sub.queue.get_nowait() for _ in range(sub.queue.qsize())).decode("utf-8")
        self.assertIn("event: program.updated", frames)
        self.assertEqual(self.audit("program.access_corrected"), [{"slug": "scout", "from": {"allow_sudo": 0}, "to": {"allow_sudo": 1}}])
        # Now it can be switched off: before, "off" was no change and never got to gridctl.
        calls = len(backend.calls)
        await self.call("PUT", self.path, {"allow_sudo": False})
        self.assertIn(("program-sudo", "scout", "off"), backend.calls[calls:])

    async def test_everything_it_says(self):
        self.vm.update(internet="off", localnet=["192.168.1.20:8080"])
        await self.look()
        self.assertEqual(self.access(), (0, 0, '["192.168.1.20:8080"]'))
        self.vm.update(internet="on", localnet=[])
        await self.look()
        self.assertEqual(self.access(), (0, 1, None))
        self.vm.update(sudo="on")
        await self.look()
        self.assertEqual((self.access(), len(self.audit("program.access_corrected"))), ((1, 1, None), 3))
        await self.look()
        self.assertEqual(len(self.audit("program.access_corrected")), 3)        # nothing to correct

    async def test_a_program_with_sudo_cannot_make_itself_look_harmless(self):
        """It is root there: it can take its own line out of sudoers, and keep a copy of it."""
        await self.call("PUT", self.path, {"allow_sudo": True, "local_network": ["192.168.1.20"]})
        self.vm.update(sudo="off", internet="off", localnet=[])
        await self.look()
        self.assertEqual((self.access(), self.audit("program.access_corrected")), ((1, 1, '["192.168.1.20"]'), []))
        await self.call("PUT", self.path, {"allow_internet": False})
        self.vm.update(internet="on", localnet=["192.168.1.21"])
        await self.look()                                   # more than the row says is believed
        self.assertEqual(self.access(), (1, 1, '["192.168.1.20","192.168.1.21"]'))
        self.vm.update(localnet=[f"192.168.2.{n}" for n in range(1, localnet.MAX_ENTRIES + 1)])
        await self.look()                                   # but the list does not grow for ever
        self.assertEqual(self.access(), (1, 1, '["192.168.1.20","192.168.1.21"]'))
        # The user can still take it away: that is a change, and gets to gridctl.
        calls = len(self.h.ctx.gridctl.backend.calls)
        await self.call("PUT", self.path, {"allow_sudo": False})
        self.assertIn(("program-sudo", "scout", "off"), self.h.ctx.gridctl.backend.calls[calls:])

    async def test_sudo_that_is_new_makes_the_rest_doubtful(self):
        self.vm.update(sudo="on", internet="off", localnet=[])
        self.db.x("UPDATE programs SET local_network='[\"192.168.1.20\"]' WHERE id=?", (self.scout,))
        await self.look()
        self.assertEqual(self.access(), (1, 1, '["192.168.1.20"]'))

    async def test_rules_that_are_not_loaded_do_not_count(self):
        """gridctl writes its file first and loads the rules afterwards."""
        self.vm.update(internet="off", localnet=["192.168.1.20"], firewall="missing")
        await self.look()
        self.assertEqual(self.access(), (0, 1, None))
        self.vm.update(sudo="on")
        await self.look()
        self.assertEqual(self.access(), (1, 1, None))       # sudo is not a firewall rule

    async def test_while_the_desktop_is_down(self):
        self.h.ctx.programd.backend.down.add("scout")
        self.vm.update(desktop="inactive", programd="inactive")
        await self.look()
        sub = self.h.ctx.events.subscribe()
        self.vm["sudo"] = "on"
        await self.look(again=False)
        self.assertEqual((self.access(), self.programs._desk["scout"][0]), ((1, 1, None), "stopped"))
        self.assertIn("event: program.updated", sub.queue.get_nowait().decode("utf-8"))

    async def test_the_page_that_asks_gets_the_corrected_value(self):
        for path in (self.path, "/api/programs", "/api/state"):
            self.db.x("UPDATE programs SET allow_sudo=0")
            self.vm["sudo"] = "on"
            self.programs._fw_checked.clear()
            self.programs._desk.clear()
            answer = await self.call("GET", path)
            with self.subTest(path=path):
                self.assertTrue((answer["program"] if "program" in answer else answer["programs"][0])["allow_sudo"])

    async def test_off_is_sent_again_after_an_on_that_failed(self):
        """The row says "off" already, and the "on" may be about to end well."""
        backend = self.h.ctx.gridctl.backend
        for body, command, row in (({"allow_sudo": True}, "program-sudo", {"allow_sudo": False}),
                                   ({"allow_internet": False}, "program-internet", {"allow_internet": True}),
                                   ({"local_network": ["192.168.1.20"]}, "program-localnet", {"local_network": []})):
            with self.subTest(command=command):
                def sent():
                    return [call for call in backend.calls if call[0] == command]
                backend.fail[command] = "timed out after 120 s"
                await self.call("PUT", self.path, body, expect=502)
                await self.look()
                await self.call("PUT", self.path, row, expect=502)
                self.assertEqual(len(sent()), 2)
                backend.fail.clear()
                await self.call("PUT", self.path, {"name": "Scout 2"})      # has nothing to do with it
                self.assertEqual(len(sent()), 2)
                await self.call("PUT", self.path, row)
                await self.call("PUT", self.path, row)                      # no change, and no doubt any more
                self.assertEqual((len(sent()), self.access()), (3, (0, 1, None)))
        backend.fail["program-sudo"] = "timed out after 120 s"
        await self.call("PUT", self.path, {"allow_sudo": True}, expect=502)
        await self.call("DELETE", self.path)
        self.assertEqual(self.programs._unsure, set())      # the next one with the name starts without it

    async def test_what_cannot_be_read_changes_nothing(self):
        for said in ({"sudo": "maybe", "internet": None, "localnet": ["example.com"]}, {"sudo": True, "internet": 1, "localnet": {"a": 1}},
                     {"sudo": ["on"]}):
            self.vm = said
            await self.look()
            self.assertEqual(self.access(), (0, 1, None), said)
        self.vm = {}                                        # an older gridctl
        await self.look()
        self.assertEqual((self.access(), self.audit("program.access_corrected")), ((0, 1, None), []))

    async def test_an_answer_from_before_a_change_does_not_count(self):
        """Asked first, then the user changes it, then the answer arrives."""
        async def run(real, cmd, args, stdin):
            out = await real(cmd, args, stdin)
            if cmd == "program-status" and not self.row()["allow_sudo"]:
                await self.call("PUT", self.path, {"allow_sudo": True})
            return out
        self.patch_grid(run)
        await self.look()
        self.assertEqual((self.access(), self.audit("program.access_corrected")), ((1, 1, None), []))

    async def test_an_answer_during_a_change_does_not_count(self):
        """gridctl has done it, and the row comes next."""
        async def run(real, cmd, args, stdin):
            out = await real(cmd, args, stdin)
            if cmd == "program-sudo":
                self.vm["sudo"] = "on"
                await self.look()
            return out
        self.patch_grid(run)
        await self.call("PUT", self.path, {"allow_sudo": True})
        self.assertEqual((self.access(), self.asked, self.audit("program.access_corrected")), ((1, 1, None), ["scout"], []))

    async def test_a_delete_that_takes_access_away_first_is_no_news(self):
        async def run(real, cmd, args, stdin):
            if cmd == "program-delete":
                self.vm["internet"] = "off"
                await self.look()
            return await real(cmd, args, stdin)
        self.patch_grid(run)
        await self.call("DELETE", self.path)
        self.assertEqual((self.asked, self.audit("program.access_corrected")), (["scout"], []))

    async def test_a_program_that_is_being_made_is_not_ready_to_be_asked(self):
        async def run(real, cmd, args, stdin):
            if cmd == "program-status" and args[0] == "nova":
                self.asked.append("nova")
                return {"desktop": "inactive", "programd": "inactive", "internet": "off", "firewall": "ok"}
            if cmd == "program-create":
                down.add("nova")
                await self.programs.refresh("nova", force=True)
                down.clear()
            return await real(cmd, args, stdin)
        down = self.h.ctx.programd.backend.down
        self.patch_grid(run)
        nova = await self.h.make_program("Nova")
        self.assertEqual((nova["allow_internet"], self.asked, self.audit("program.access_corrected")), (True, ["nova"], []))

    async def test_teams_go_by_what_the_vm_says(self):
        other = (await self.h.make_program("Nova"))["id"]
        await self.call("POST", "/api/teams/changes", {"revision": 0, "changes": [
            {"op": "unit.add", "name": "Coding", "member_ids": [self.scout, other]}]})
        self.assertEqual(len((await self.call("GET", "/api/teams/links"))["links"]), 2)
        self.vm["sudo"] = "on"
        await self.look()
        self.assertEqual((await self.call("GET", "/api/teams/links"))["links"], [])
        self.assertEqual((await self.call("GET", "/api/state"))["teams"]["needs_you"], 1)


class ChangeTests(Case):
    async def test_a_wrong_value_stores_nothing(self):
        before, calls = self.row(), len(self.h.ctx.gridctl.backend.calls)
        for paused in ("x", [], {"on": True}):
            await self.call("PUT", self.path, {"allow_sudo": True, "name": "New", "paused": paused}, expect=400)
        self.assertEqual((self.row(), len(self.h.ctx.gridctl.backend.calls)), (before, calls))

    async def test_a_program_deleted_while_gridctl_works(self):
        """Its id may belong to another program by then, which must get nothing of it."""
        for body, command in (({"allow_sudo": True}, "program-sudo"), ({"local_network": ["192.168.1.20"], "name": "New"}, "program-localnet")):
            # Another one differs in its slug, or was made later under the same one.
            for recreate in (None, ("scout", "later"), ("other", self.row()["created_at"])):
                async def run(real, cmd, args, stdin):
                    out = await real(cmd, args, stdin)
                    if cmd == command:
                        created = self.row()["created_at"]
                        self.db.x("DELETE FROM programs WHERE id=?", (self.scout,))
                        if recreate:
                            self.db.x("INSERT INTO programs(id, slug, name, allow_sudo, allow_internet, created_at) "
                                      "VALUES(?, ?, 'Another', 0, 1, ?)",
                                      (self.scout, recreate[0], "later" if recreate[1] == "later" else created))
                    return out
                with self.subTest(command=command, recreate=recreate):
                    backend = self.h.ctx.gridctl.backend
                    real = backend.run
                    with mock.patch.object(backend, "run", lambda cmd, args, stdin: run(real, cmd, args, stdin)):
                        answer = await self.call("PUT", self.path, body, expect=404)
                    self.assertEqual(answer, {"error": "No such program"})
                    row = self.row()
                    self.assertEqual(row and (row["name"], row["allow_sudo"], row["local_network"]), ("Another", 0, None) if recreate else None)
                    self.db.x("DELETE FROM programs WHERE id=?", (self.scout,))
                    self.scout = (await self.h.make_program("Scout"))["id"]
                    self.path = f"/api/programs/{self.scout}"
        self.assertEqual(self.audit("program.allow_sudo"), [])

    async def test_a_program_deleted_while_it_is_paused(self):
        async def gone(program_id, paused):
            self.db.x("DELETE FROM programs WHERE id=?", (program_id,))
        with mock.patch.object(self.programs, "set_paused", gone):
            self.assertEqual(await self.call("PUT", self.path, {"paused": True}, expect=404), {"error": "No such program"})

    async def test_a_damaged_creation_time_is_no_other_program(self):
        self.db.x("UPDATE programs SET created_at=CAST(? AS TEXT)", (b"2026-\xff",))
        await self.call("PUT", self.path, {"allow_sudo": True, "name": "New"})
        await self.call("PUT", self.path + "/resources", {"resources": [{**SERVER, "env": {"TOKEN": "x"}}]})
        self.assertEqual((self.row()["name"], self.access()), ("New", (1, 1, None)))

    def hold(self, command):
        """gridctl starts this command and ends it when the event is set."""
        started, end = asyncio.Event(), asyncio.Event()

        async def run(real, cmd, args, stdin):
            if cmd == command:
                started.set()
                await end.wait()
            return await real(cmd, args, stdin)
        self.patch_grid(run)
        return started, end

    async def test_off_while_on_is_under_way(self):
        """The row still says "off" then. It is a change all the same, and the last word."""
        started, end = self.hold("program-sudo")
        on = asyncio.create_task(self.call("PUT", self.path, {"allow_sudo": True}))
        await started.wait()
        off = asyncio.create_task(self.call("PUT", self.path, {"allow_sudo": False}))
        await self.call("PUT", self.path, {"paused": True})         # does not wait for the VM
        self.assertFalse(on.done() or off.done())
        end.set()
        self.assertTrue((await on)["program"]["allow_sudo"])
        self.assertFalse((await off)["program"]["allow_sudo"])
        self.assertEqual((self.access()[0], self.h.ctx.gridctl.backend.programs["scout"]["sudo"]), (0, False))

    async def test_a_second_delete_does_not_take_the_next_program(self):
        started, end = self.hold("program-delete")
        one = asyncio.create_task(self.call("DELETE", self.path))
        await started.wait()
        two = asyncio.create_task(self.call("DELETE", self.path, expect=404))
        new = asyncio.create_task(self.h.make_program("Precious"))
        await self.call("GET", "/api/programs")                     # both have arrived
        end.set()
        await asyncio.gather(one, two)
        precious = await new
        self.assertEqual([p["id"] for p in (await self.call("GET", "/api/programs"))["programs"]], [precious["id"]])
        self.assertEqual([call for call in self.h.ctx.gridctl.backend.calls if call[0] == "program-delete"], [("program-delete", "scout")])

    async def failing_create(self, name, during=None):
        async def run(real, cmd, args, stdin):
            if cmd == "program-create":
                if during is not None:
                    await during()
                raise GridctlError("useradd exploded")
            return await real(cmd, args, stdin)
        backend = self.h.ctx.gridctl.backend
        real = backend.run
        with mock.patch.object(backend, "run", lambda cmd, args, stdin: run(real, cmd, args, stdin)):
            await self.call("POST", "/api/programs", {"name": name}, expect=502)

    async def test_files_from_before_a_create_that_fails_stay(self):
        """The database was lost or is an older copy, and the brains are still there."""
        old = self.h.ctx.brain.data_dir / "programs" / "atlas" / "brain" / "MEMORY.md"
        old.parent.mkdir(parents=True)
        old.write_text("a year of notes", encoding="utf-8")
        await self.failing_create("Atlas")
        self.assertEqual(old.read_text(encoding="utf-8"), "a year of notes")
        self.assertEqual(self.db.q("SELECT * FROM brain_meta WHERE program_id=?", (self.scout + 1,)), [])

    async def test_pages_hear_that_a_program_could_not_be_created(self):
        """They have it in their list as soon as anything about it was sent."""
        sub = self.h.ctx.events.subscribe()
        await self.failing_create("Doomed", lambda: self.call("PUT", f"/api/programs/{self.scout + 1}", {"role": "x"}))
        frames = [sub.queue.get_nowait().decode("utf-8").split("\n", 1) for _ in range(sub.queue.qsize())]
        self.assertEqual([json.loads(body.strip()[6:]) for head, body in frames if head == "event: program.deleted"], [{"id": self.scout + 1}])

    async def test_resources_that_waited_for_a_create_that_failed(self):
        """With variables they go through gridctl, which is busy with the create. Then the program is gone."""
        doomed, put = self.scout + 1, []

        async def during():
            put.append(asyncio.create_task(self.call("PUT", f"/api/programs/{doomed}/resources",
                                                     {"resources": [{**SERVER, "env": {"TOKEN": "hush"}}]}, expect=404)))
            while not self.h.ctx.gridctl._lock._waiters:
                await asyncio.sleep(0.005)
        await self.failing_create("Doomed", during)
        self.assertEqual(await put[0], {"error": "No such program"})
        self.assertEqual(self.db.q("SELECT * FROM resources"), [])
        self.assertEqual(self.audit("resources.update"), [])

    async def delete_of_one_that_cannot_be_created(self, error, wait_in_vnc):
        """DELETE while the program is still being made. Then its create fails, which frees its id, and
        another program is made. Returns the answer to the DELETE and the other program."""
        backend, creating, fail, deleting, go_on = self.h.ctx.gridctl.backend, *(asyncio.Event() for _ in range(4))

        async def run(real, cmd, args, stdin):
            if cmd == "program-create" and not creating.is_set():
                creating.set()
                await fail.wait()
                raise GridctlError(error)
            if cmd == "program-delete" and not wait_in_vnc:
                deleting.set()
                await go_on.wait()
            return await real(cmd, args, stdin)

        async def close(program_id):
            if wait_in_vnc:
                deleting.set()
                await go_on.wait()
        self.patch_grid(run)
        with mock.patch.object(self.h.ctx.vnc, "close_program", close):
            create = asyncio.create_task(self.call("POST", "/api/programs", {"name": "Doomed"}, expect=502))
            await creating.wait()
            delete = asyncio.create_task(self.call("DELETE", f"/api/programs/{self.scout + 1}", expect=404))
            while not (deleting.is_set() if wait_in_vnc else self.h.ctx.gridctl._lock._waiters):
                await asyncio.sleep(0.005)
            fail.set()
            await asyncio.gather(create, deleting.wait())
            another = asyncio.create_task(self.h.make_program("Doomed" if wait_in_vnc else "Precious"))
            while self.db.one("SELECT 1 AS n FROM programs WHERE id=?", (self.scout + 1,)) is None:
                await asyncio.sleep(0.005)
            if wait_in_vnc:
                await another
            go_on.set()
            self.assertEqual(await delete, {"error": "No such program"})
            program = await another
        self.assertEqual(program["id"], self.scout + 1)
        self.assertEqual([p["id"] for p in (await self.call("GET", "/api/programs"))["programs"]], [self.scout, self.scout + 1])
        self.assertEqual(sorted(backend.programs), sorted(["scout", program["slug"]]))
        self.assertNotIn(program["id"], self.h.ctx.review._gone)

    async def test_a_delete_before_gridctl_while_the_create_fails(self):
        await self.delete_of_one_that_cannot_be_created("useradd exploded", True)

    async def test_a_delete_in_gridctl_while_the_create_fails(self):
        await self.delete_of_one_that_cannot_be_created("display 11 is already used by program 'old'", False)

    async def test_a_program_deleted_while_it_is_made(self):
        """The create succeeds, and the delete was next in the queue."""
        await self.call("PUT", "/api/resources/shared", {"resources": [{**SERVER, "env": {"TOKEN": "x"}}]})    # one more step for the create
        started, end = self.hold("program-create")
        create = asyncio.create_task(self.call("POST", "/api/programs", {"name": "Nova"}, expect=404))
        await started.wait()
        delete = asyncio.create_task(self.call("DELETE", f"/api/programs/{self.scout + 1}"))
        while not self.h.ctx.gridctl._lock._waiters:
            await asyncio.sleep(0.005)
        end.set()
        await delete
        self.assertEqual(await create, {"error": "The program was deleted while it was being made"})
        self.assertEqual([p["id"] for p in (await self.call("GET", "/api/programs"))["programs"]], [self.scout])

    async def test_a_change_that_comes_after_the_delete(self):
        """gridctl does not know the program any more then. That is a 404 and not a fault of the VM."""
        for path, body in ((self.path, {"allow_sudo": True}), (self.path + "/resources", {"resources": [{**SERVER, "env": {"TOKEN": "x"}}]})):
            async def run(real, cmd, args, stdin):
                if cmd in ("program-sudo", "program-env"):
                    self.db.x("DELETE FROM programs WHERE id=?", (self.scout,))
                    raise GridctlError("unknown program 'scout'")
                return await real(cmd, args, stdin)
            with self.subTest(path=path):
                row = self.row()
                self.patch_grid(run)
                self.assertEqual(await self.call("PUT", path, body, expect=404), {"error": "No such program"})
                self.db.x("INSERT INTO programs(%s) VALUES(%s)" % (", ".join(row), ", ".join("?" * len(row))), tuple(row.values()))
        self.assertNotIn(self.scout, self.h.ctx.env_dirty)

    async def test_a_request_that_arrives_slowly(self):
        """It was for the first Scout. By the time it is complete there is another one with the id."""
        for path, body in ((self.path, {"allow_sudo": True}), (self.path + "/resources", {"resources": [{**SERVER, "env": {"TOKEN": "hush"}}]})):
            raw, begun, go_on = json.dumps(body).encode("utf-8"), asyncio.Event(), asyncio.Event()

            async def slowly():
                yield raw[:5]
                begun.set()
                await go_on.wait()
                yield raw[5:]
            with self.subTest(path=path), mock.patch.object(api_util, "get_ctx", wraps=api_util.get_ctx) as looked_up:
                put = asyncio.create_task(self.h.client.put(path, data=slowly(), headers={**H, "Content-Type": "application/json"}))
                await begun.wait()
                while not looked_up.called:
                    await asyncio.sleep(0.005)
                self.db.x("UPDATE programs SET created_at='later' || id || ? WHERE id=?", (path, self.scout))
                go_on.set()
                self.assertEqual((await put).status, 404)
        scout = self.h.ctx.gridctl.backend.programs["scout"]
        self.assertEqual((self.access(), scout["sudo"], scout["env"], self.db.q("SELECT * FROM resources")), ((0, 1, None), False, "", []))

    async def test_variables_that_were_written_after_the_timeout(self):
        """The same as with access: the server gave up, root went on. "No such variable" must reach the file."""
        async def run(real, cmd, args, stdin):
            out = await real(cmd, args, stdin)
            if cmd == "program-env" and "hush" in stdin:
                raise GridctlError("timed out after 120 s")
            return out
        self.patch_grid(run)
        await self.call("PUT", self.path + "/resources", {"resources": [{**SERVER, "env": {"TOKEN": "hush"}}]}, expect=502)
        await self.call("PUT", self.path + "/resources", {"resources": []})
        self.assertEqual((self.h.ctx.gridctl.backend.programs["scout"]["env"], self.scout in self.h.ctx.env_dirty), ("", False))

    async def test_variables_of_resources_that_were_not_stored(self):
        """The file on the VM has them already; it is written again with the next change or start."""
        item, env = {**SERVER, "env": {"TOKEN": "hush"}}, self.h.ctx.gridctl.backend.programs["scout"]
        with mock.patch.object(api_resources, "_store", side_effect=RuntimeError("x")):
            await self.call("PUT", self.path + "/resources", {"resources": [item]}, expect=500)
        self.assertIn("hush", env["env"])
        self.assertIn(self.scout, self.h.ctx.env_dirty)
        await self.call("PUT", self.path + "/resources", {"resources": []})         # no change for the rows
        self.assertEqual((env["env"], self.scout in self.h.ctx.env_dirty), ("", False))

    async def test_a_program_that_could_not_be_created_leaves_nothing(self):
        """It is in the list while its desktop is made, so it can be given things; its id is used again."""
        doomed = self.scout + 1

        async def during():
            await self.call("PUT", f"/api/programs/{doomed}/resources", {"resources": [SERVER]})
            await self.call("POST", f"/api/programs/{doomed}/messages", {"text": "hello"})
            await self.call("PUT", f"/api/programs/{doomed}/brain/NOTES.md", {"content": "secret plan"}, expect=201)
            self.assertTrue(brain.exists())
        brain = self.h.ctx.brain.data_dir / "programs" / "doomed"
        await self.failing_create("Doomed", during)
        self.assertFalse(brain.exists())
        for table in ("programs WHERE id", "resources WHERE program_id", "messages WHERE program_id", "brain_meta WHERE program_id"):
            self.assertEqual(self.db.q(f"SELECT * FROM {table}=?", (doomed,)), [], table)
        self.assertIn(("program_deleted", doomed), self.h.runtime.calls)            # ends a run that had begun
        again = await self.h.make_program("Fine")
        self.assertEqual((again["id"], (await self.call("GET", f"/api/programs/{doomed}/resources"))["resources"]), (doomed, []))

    async def test_a_server_and_its_grants_go_together(self):
        """If the grants cannot be removed, the server stays too: another one with its name would inherit them."""
        for path, body in ((self.path + "/resources", {"resources": []}), ("/api/resources/shared", {"resources": []}), (None, {"audience": []})):
            with self.subTest(path=path):
                where = path or "/api/resources/shared"
                await self.call("PUT", where, {"resources": [SERVER]})
                await self.call("PUT", self.path, {"allowed_tools": ["mcp__files__read"]})
                rid = self.db.one("SELECT id FROM resources")["id"]
                path = path or f"/api/resources/shared/{rid}/audience"
                with mock.patch.object(api_resources, "_prune_mcp_grants", side_effect=RuntimeError("x")):
                    await self.call("PUT", path, body, expect=500)
                self.assertEqual((self.db.one("SELECT COUNT(*) AS n FROM resources")["n"], self.db.q("SELECT * FROM shared_audience"),
                                  json.loads(self.row()["allowed_tools"])), (1, [], ["mcp__files__read"]))
                await self.call("PUT", path, body)
                self.assertEqual(json.loads(self.row()["allowed_tools"]), [])
                await self.call("PUT", where, {"resources": []})

    async def test_a_changed_tool_is_taken_from_all_programs_before_the_first_is_published(self):
        """What depends on all of them is then worked out once, and not once for each of up to 64."""
        ids = [self.scout, *[(await self.h.make_program(name))["id"] for name in ("Nova", "Iris", "Atlas")]]
        await self.call("PUT", "/api/resources/shared", {"resources": [SERVER]})
        await self.call("POST", "/api/teams/changes", {"revision": 0, "changes": [{"op": "unit.add", "name": "Coding", "member_ids": ids}]})
        for program_id in ids:
            await self.call("PUT", f"/api/programs/{program_id}", {"allowed_tools": ["mcp__files__read", "file_read"]})
        self.db.x("UPDATE resources SET mcp_state='{\"tools\":[{\"name\":\"read\"}]}'")
        sub = self.h.ctx.events.subscribe()
        with mock.patch.object(teams, "load", wraps=teams.load) as load:
            self.h.ctx.mcp._definitions_changed(self.db.one("SELECT * FROM resources"), 0, ["read"])
        self.assertLessEqual(load.call_count, 2)
        frames = [sub.queue.get_nowait().decode("utf-8").split("\n", 1) for _ in range(sub.queue.qsize())]
        self.assertEqual([(p["id"], p["allowed_tools"]) for p in (
            json.loads(body.strip()[6:])["program"] for head, body in frames if head == "event: program.updated")],
            [(program_id, ["file_read"]) for program_id in ids])
        self.assertEqual(self.audit("mcp.tool_changed")[0]["grants_removed"], ["scout", "nova", "iris", "atlas"])

    async def test_lists_in_lists_without_end_are_a_plain_error(self):
        reply = await self.h.client.post("/api/programs", data=b'{"name":' + b"[" * 200_000, headers=H)
        self.assertEqual((reply.status, await reply.json()), (400, {"error": "Invalid JSON"}))


if __name__ == "__main__":
    unittest.main()
