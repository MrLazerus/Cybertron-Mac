"""The server while empty space is given back: what is refused, what gives way, and how every way out ends
(SPEC 4.6, "Storage")."""

from __future__ import annotations

import asyncio
import re
import threading
import time
import unittest
from unittest import mock

from cybertron import api_resources, storage as storagemod, vault
from cybertron.runtime import Runtime
from storage_support import MB, StorageCase
from test_foundation_support import H, PASSWORD

COPYING = storagemod.COPYING


class FullRunTests(StorageCase):
    converted = False

    async def test_the_button_on_an_older_grid(self):
        self.fill.empty_space(8)
        shown = await self.call("GET", "/api/storage")
        self.assertEqual((shown["database"]["converted"], shown["database"]["mode"], shown["cannot"]["compact"]), (False, "full", ""))
        self.assertGreater(shown["database"]["free_bytes"], 7 * MB)
        job = (await self.call("POST", "/api/storage/compact", expect=202))["job"]
        self.assertEqual((job["mode"], job["phase"], job["stoppable"]), ("full", "copying", True))
        result = await self.job_done()
        self.assertEqual((result["outcome"], result["mode"]), ("done", "full"))
        self.assertGreater(result["freed"], 7 * MB)
        shown = await self.call("GET", "/api/storage")
        self.assertEqual((shown["database"]["converted"], shown["owed"], shown["job"]), (True, False, None))
        self.assertEqual(self.db.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"], 1000)
        self.assertEqual([(a, d["mode"], d["outcome"]) for a, d in self.audit()], [("storage.compact", "full", "done")])
        # From now on small steps are enough.
        self.fill.empty_space(3)
        await self.call("POST", "/api/storage/compact", expect=202)
        result = await self.job_done()
        self.assertEqual((result["outcome"], result["mode"]), ("done", "steps"))
        self.assertGreater(result["freed"], 2 * MB)

    async def test_while_it_copies_every_change_is_refused_and_afterwards_allowed(self):
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        allowed = {"/api/login", "/api/logout", "/api/setup", "/api/ticket", "/api/kill", "/api/storage/stop",
                   "/api/update/web", "/api/gpu/off", "/api/gpu/stop", "/api/gpu/pause"}           # these look for themselves, below
        for route in self.app.router.routes():
            path = route.resource.canonical if route.resource else ""
            if route.method in ("GET", "HEAD", "OPTIONS") or not path.startswith("/api/") or path in allowed:
                continue
            answer = await self.client.request(route.method, re.sub(r"\{[^}]*\}", "1", path), json={}, headers=H)
            self.assertEqual((answer.status, (await answer.json())["error"]), (409, COPYING), "%s %s" % (route.method, path))
        await self.call("POST", "/api/kill", {"on": False}, expect=409)
        with mock.patch("cybertron.api_update.require_switch_host"):
            answer = await self.call("POST", "/api/update/web", {"on": True, "confirm": True}, expect=409)
        self.assertEqual(answer["error"], COPYING)
        for name in ("off", "stop"):                            # less is always possible
            await self.call("POST", "/api/gpu/" + name, {})
        self.assertEqual((await self.call("POST", "/api/gpu/pause", {}, expect=409))["error"], "Use GPU is off.")
        self.assertEqual(self.storage.job.stop, "")             # none of it has ended the run
        for path in ("/api/state", "/api/programs", "/api/storage", "/api/audit"):
            await self.call("GET", path)                        # reading goes on
        await self.call("POST", "/api/storage/stop")
        result = await self.job_done()
        self.assertEqual(result["outcome"], "stopped")
        self.assertEqual(self.storage.maintenance(), "")
        self.assertIsNone(self.db.before_write)
        await self.call("PUT", "/api/storage/settings", {"auto": False})
        self.assertEqual(self.db.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"], 1000)
        self.assertIn(("start_queued",), self.ctx.runtime.calls)

    async def test_it_waits_for_an_env_file_because_a_write_follows(self):
        """Also for the one that looks after the key of the stored secrets, which does the same after a start."""
        program = self.db.one("SELECT id, slug FROM programs WHERE id=?", (self.fill.program("Ada"),))
        self.fill.empty_space(4)
        await self.ctx.secrets.close()
        written, real = asyncio.Event(), self.ctx.gridctl.run

        async def run(cmd, *args, **more):
            if cmd == held:
                await written.wait()
            return await real(cmd, *args, **more)
        for by_keeper, held in ((False, "program-env"), (True, "secrets-status")):
            written.clear()
            with mock.patch.object(self.ctx.gridctl, "run", run):
                if by_keeper:
                    self.ctx.env_dirty.add(program["id"])
                    self.ctx.secrets._env_due = True
                    writing = asyncio.ensure_future(self.ctx.secrets.tick())
                else:
                    writing = asyncio.ensure_future(api_resources.sync_program_env(self.ctx, program))
                await self.until(self.ctx.secrets.working if by_keeper else lambda: self.ctx.env_writing, "it is at work")
                self.assertEqual(bool(self.ctx.env_writing), not by_keeper)
                self.storage.env_wait = 0.1
                answer = await self.call("POST", "/api/storage/compact", expect=409)
                self.assertEqual(answer["error"], storagemod.WRITING_ENV)
                self.assertEqual((await self.call("GET", "/api/storage"))["cannot"]["compact"], "")
                if by_keeper:
                    self.storage.env_wait = 10.0
                    asked = asyncio.ensure_future(self.call("POST", "/api/storage/compact", expect=202))
                    await asyncio.sleep(0.15)
                    self.assertIsNone(self.storage.job)
                written.set()
                await writing
        await asked
        self.assertEqual((await self.job_done())["outcome"], "done")

    async def test_it_counts_as_cleaning_after_the_secrets_were_encrypted(self):
        """It also works with a file that is too large for what the server does by itself."""
        await self.ctx.secrets.close()
        self.assertEqual(self.db.vault.state, "ready")
        self.fill.empty_space(4)
        real = self.storage._report

        def report(*args):                      # the key arrives when the copy has been made
            self.db.vault.state = "ready"
            return real(*args)
        with mock.patch.object(self.storage, "_report", report), mock.patch.object(self.db.vault, "clean"):
            self.db.set_setting(vault.CLEANED, None)
            self.db.vault.state = "locked"
            self.storage._begin_compact("full")
            await self.job_done()
        self.assertEqual((self.db.get_setting(vault.ANEW), self.db.get_setting(vault.CLEANED)), (None, None))
        self.storage._begin_compact("full")
        with mock.patch.object(self.db, "vacuum") as vacuum:
            await self.job_done()
        self.assertFalse(vacuum.called)
        self.assertEqual((self.db.get_setting(vault.ANEW), self.db.get_setting(vault.CLEANED)), (None, "1"))

    async def test_after_a_clean_up_it_waits_in_the_same_way(self):
        ada = self.fill.program("Ada")
        self.fill.empty_space(4)
        self.fill.card(ada, 100)
        self.fill.message(ada, 95)
        await self.ctx.secrets.close()
        plan = await self.call("POST", "/api/storage/preview", {"days": {"details": 90}})
        self.ctx.env_writing[ada] = mock.Mock()
        await self.call("POST", "/api/storage/cleanup", {"plan": plan["plan"], "compact": True}, expect=202)
        await asyncio.sleep(0.3)
        self.assertEqual(self.storage.job.kind, "cleanup")
        self.ctx.env_writing.clear()
        await self.until(lambda: any(r["kind"] == "compact" for r in self.storage.results), "it goes on with the copy")
        self.assertEqual([(r["kind"], r["outcome"]) for r in self.storage.results], [("cleanup", "done"), ("compact", "done")])

    async def test_the_gate_is_closed_before_the_helper_exists(self):
        seen = []

        class Watched(storagemod.Helper):
            def __init__(helper, argv):
                seen.append((argv[4], self.storage.maintenance(), self.db.before_write is not None,
                             self.db.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"]))
                super().__init__(argv)
        with mock.patch.object(storagemod, "Helper", Watched):
            await self.call("POST", "/api/storage/compact", expect=202)
            await self.job_done()
        self.assertEqual(seen, [("full", COPYING, True, 0), ("finish", "", False, 0)])

    async def test_the_kill_switch_does_not_wait(self):
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        began = time.monotonic()
        await self.call("POST", "/api/kill", {"on": True})
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual((await self.job_done())["outcome"], "write")
        self.assertEqual(self.db.get_setting("kill"), "1")
        self.assertEqual(self.db.one("PRAGMA integrity_check")["integrity_check"], "ok")

    async def test_a_write_from_another_thread_goes_ahead(self):
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        thread = threading.Thread(target=self.db.set_setting, args=("from-a-thread", "1"))
        thread.start()
        self.assertEqual((await self.job_done())["outcome"], "write")
        await asyncio.to_thread(thread.join, 10)
        self.assertEqual(self.db.get_setting("from-a-thread"), "1")

    async def test_audit_entries_are_kept_and_written_in_order(self):
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        with self.assertLogs("cybertron.audit", "INFO") as logs:
            for number in range(3):
                self.ctx.audit.log("system", "test.entry", {"n": number})
        self.assertEqual(len([line for line in logs.output if "test.entry" in line]), 3)
        self.assertEqual(self.audit("test."), [])
        self.assertEqual(self.storage.job.stop, "")
        await self.call("POST", "/api/storage/stop")
        await self.job_done()
        self.assertEqual(self.audit("test."), [("test.entry", {"n": n}) for n in range(3)])

    async def test_too_many_audit_entries_end_it(self):
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        for number in range(501):
            self.ctx.audit.log("system", "test.entry", {"n": number})
        self.assertEqual((await self.job_done())["outcome"], "write")
        numbers = [e["detail"] for e in reversed(self.ctx.audit.entries(2000)) if e["action"] == "test.entry"]
        self.assertEqual(numbers, ['{"n":%d}' % n for n in range(501)])

    async def test_when_it_cannot_start(self):
        runtime = self.ctx.runtime
        runtime.busy = [{"id": 1, "name": "Ada", "status": "working", "queued": 0}, {"id": 2, "name": "Ben", "status": "paused", "queued": 0}]
        error = (await self.call("POST", "/api/storage/compact", expect=409))["error"]
        self.assertTrue(error.startswith("Ada and Ben have unfinished work"), error)
        self.assertEqual((await self.call("GET", "/api/storage"))["cannot"]["compact"], error)
        runtime.busy, runtime.queued = [], [{"id": 1, "name": "Ada"}]
        self.assertIn("A message is waiting for Ada", (await self.call("POST", "/api/storage/compact", expect=409))["error"])
        runtime.queued = []
        self.storage.disk = lambda: {"free_bytes": 0, "total_bytes": 10}
        self.storage.spare = 1_200_000_000
        self.assertIn("1.2 GB more free disk space is needed", (await self.call("POST", "/api/storage/compact", expect=409))["error"])
        self.assertIsNone(self.storage.job)
        self.assertEqual(self.storage.maintenance(), "")

    async def test_space_that_the_write_ahead_file_takes_already_counts_as_free(self):
        space = {"bytes": 1000, "free_bytes": 400, "wal_bytes": 900, "converted": False}
        self.storage.disk, self.storage.spare = (lambda: {"free_bytes": 500, "total_bytes": 1}), 0
        self.assertEqual(self.storage.space_needed("full", space), 0)
        self.assertEqual(self.storage.space_needed("full", {**space, "wal_bytes": 0}), 820)

    async def test_the_time_is_up(self):
        self.holding_helper()
        self.storage.seconds["full"] = 0.3
        await self.call("POST", "/api/storage/compact", expect=202)
        self.assertEqual((await self.job_done())["outcome"], "time")
        self.assertEqual(self.storage.maintenance(), "")

    async def test_the_server_stops_while_it_copies(self):
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        helper = self.storage._helper
        self.ctx.audit.log("system", "test.entry", "")
        began = time.monotonic()
        await self.stop()
        self.assertLess(time.monotonic() - began, 10)
        self.assertIsNotNone(helper.process.poll())
        await self.boot()
        self.assertEqual(len(self.audit("test.")), 1)           # what was held back is there
        self.assertEqual(self.db.one("PRAGMA integrity_check")["integrity_check"], "ok")


class LoginTests(StorageCase):
    converted = False
    auth_mode = "password"

    async def test_a_wrong_password_and_a_strangers_logout_do_not_end_it_but_a_login_does(self):
        setup = await self.call("POST", "/api/setup", {"token": "setup-token-for-tests", "password": PASSWORD})
        self.assertTrue(setup["ok"])
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        self.client.session.cookie_jar.clear()
        for path, body, status in (("/api/login", {"password": "wrong password"}, 401), ("/api/logout", {}, 200)):
            answer = await self.client.request("POST", path, json=body, headers={**H, "Cookie": "cybertron_session=made-up"})
            self.assertEqual(answer.status, status)
        self.assertEqual(self.storage.job.stop, "")
        self.assertEqual(self.audit("auth.login"), [])
        await self.call("POST", "/api/login", {"password": PASSWORD})
        self.assertEqual((await self.job_done())["outcome"], "write")
        self.assertEqual([action for action, _ in self.audit("auth.login")], ["auth.login_failed", "auth.login"])
        before = len(self.db.q("SELECT 1 AS n FROM sessions"))
        await self.call("POST", "/api/logout", {})
        self.assertEqual(len(self.db.q("SELECT 1 AS n FROM sessions")), before - 1)


class RealRuntimeTests(StorageCase):
    converted = False
    runtime = Runtime

    async def test_an_idle_server_completes_it_without_one_write(self):
        """All periodic loops run much faster than usual, and a page is open. Finds writers nobody thought of."""
        from cybertron import programs, team_messages
        await self.call("POST", "/api/programs", {"name": "Ada"}, expect=201)
        await self.call("POST", "/api/programs/1/routines", {"name": "R", "schedule": "every 1h", "prompt": "x"}, expect=201)
        self.db.x("UPDATE routines SET next_run_at='2020-01-01T00:00:00Z'")
        await self.until(lambda: not self.ctx.runtime.busy_programs(), "the program is idle")
        self.db.x("INSERT INTO team_messages(state, kind, created_at) VALUES('waiting','note','2020-01-01T00:00:00Z')")
        writes = []
        copying = self.holding_helper()
        self.ctx.runtime.scheduler.poll_seconds = 0.05
        with mock.patch.object(team_messages, "TICK_SECONDS", 0.05):
            await self.call("POST", "/api/storage/compact", expect=202)
            await copying()
            give_way = self.db.before_write
            self.db.before_write = lambda: (writes.append("".join(__import__("traceback").format_stack()[-6:])), give_way())
            self.ctx.runtime.scheduler.poke()
            for _ in range(15):
                self.ctx.team_messages.tick()
                await self.ctx.updates.tick()
                await self.ctx.gpu.tick()
                await self.ctx.runtime.scheduler.tick()
                self.ctx.programs._correct_access("ada", {"sudo": "on", "internet": "on", "firewall": "ok"})
                for path in ("/api/state", "/api/programs", "/api/programs/1/messages", "/api/storage", "/api/update", "/api/host", "/api/gpu",
                             "/api/gpu/units", "/api/gpu/log"):
                    await self.call("GET", path)
                self.storage.look_idle()
                await asyncio.sleep(0.02)
            self.assertEqual(writes, [])
            self.assertEqual(self.storage.job.stop, "")
            await self.call("POST", "/api/storage/stop")
            await self.job_done()
        self.assertTrue(programs)
        # The routine that came due has not been skipped: it runs now.
        await self.until(lambda: (self.db.one("SELECT last_run_at FROM routines") or {}).get("last_run_at"), "the routine runs")

    async def test_what_an_mcp_server_says_is_stored_afterwards(self):
        rid = self.db.x("INSERT INTO resources(program_id, name, kind, location, mcp) VALUES(0,'M','mcp','', ?)",
                        ('{"transport":"http","url":"http://x.invalid/"}',))
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        self.ctx.mcp.invalidate(rid)
        self.assertEqual(self.storage.job.stop, "")
        self.assertIsNone(self.db.one("SELECT mcp_state FROM resources")["mcp_state"])
        await self.call("POST", "/api/storage/stop")
        await self.job_done()
        self.assertIn("stale", self.db.one("SELECT mcp_state FROM resources")["mcp_state"])

    async def test_no_work_starts_while_it_copies_and_queued_work_goes_on_afterwards(self):
        await self.call("POST", "/api/programs", {"name": "Ada"}, expect=201)
        await self.until(lambda: not self.ctx.runtime.busy_programs(), "the program is idle")
        runtime = self.ctx.runtime
        state = runtime._state(1)
        copying = self.holding_helper()
        from cybertron.runtime import _Pending
        state.queue.append(_Pending(text="hello", source="user", message_id=None))
        self.assertIn("A message is waiting for Ada", (await self.call("POST", "/api/storage/compact", expect=409))["error"])
        waiting = list(state.queue)
        state.queue.clear()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()
        self.assertEqual(runtime.held(), COPYING)
        state.queue.extend(waiting)             # as if it had arrived in the same moment
        runtime._ensure_worker(state)
        await asyncio.sleep(0.1)
        self.assertEqual(len(state.queue), 1)
        await self.call("POST", "/api/storage/stop")
        await self.until(lambda: not state.queue, "the queued message is worked on without another one")


class StepRunTests(StorageCase):
    async def test_the_button_needs_no_gate(self):
        self.fill.empty_space(12)
        began = []
        begin = self.storage._close_gate
        self.storage._close_gate = lambda: (began.append(1), begin())
        await self.call("POST", "/api/storage/compact", expect=202)
        self.db.set_setting("meanwhile", "1")
        result = await self.job_done()
        self.assertEqual((result["outcome"], result["mode"], began), ("done", "steps", []))
        self.assertEqual(self.db.space()["free_bytes"], 0)

    async def test_a_program_that_starts_to_work_ends_it(self):
        self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await self.until(lambda: self.storage._helper is not None, "the helper runs")
        self.ctx.runtime.busy = [{"id": 1, "name": "Ada", "status": "working", "queued": 0}]
        self.assertEqual((await self.job_done())["outcome"], "busy")

    async def test_an_upgrade_that_waits_ends_it(self):
        self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await self.until(lambda: self.storage._helper is not None, "the helper runs")
        began = time.monotonic()
        with mock.patch.object(self.ctx.updates, "hold", lambda: "waiting"):
            self.assertEqual((await self.job_done())["outcome"], "upgrade")
        self.assertLess(time.monotonic() - began, 1)

    async def test_measuring_ends_when_the_button_is_pressed(self):
        self.fill.empty_space(2)
        gone = threading.Event()

        def slow(reader, folder):
            while not reader.stopped:
                time.sleep(0.01)
            gone.set()
            reader.q("SELECT 1")
        with mock.patch.object(storagemod.data, "measure", slow):
            await self.call("POST", "/api/storage/measure", expect=202)
            await self.until(lambda: self.storage._readers, "it reads")
            self.assertEqual((await self.call("GET", "/api/storage"))["cannot"]["compact"], "")
            await self.call("POST", "/api/storage/compact", expect=202)
        self.assertTrue(gone.is_set())
        self.assertEqual((await self.job_done())["outcome"], "done")


class IdleTests(StorageCase):
    async def test_two_quiet_looks_start_small_steps(self):
        self.fill.empty_space(4)
        self.storage.look_idle()
        self.assertIsNone(self.storage.job)
        self.ctx.runtime.busy = [{"id": 1, "name": "Ada", "status": "working", "queued": 0}]
        self.storage.look_idle()                    # not quiet: it counts from the beginning again
        self.ctx.runtime.busy = []
        self.storage.look_idle()
        self.assertIsNone(self.storage.job)
        self.storage.look_idle()
        self.assertEqual((self.storage.job.mode, self.storage.job.automatic), ("steps", True))
        self.assertEqual((await self.job_done())["outcome"], "done")
        self.assertEqual(self.audit()[-1][1]["mode"], "steps")

    async def test_not_with_the_toggle_off_nor_for_a_little(self):
        self.storage.worth["steps"] = 100 * MB
        self.fill.empty_space(4)
        for _ in range(4):
            self.storage.look_idle()
        self.assertIsNone(self.storage.job)
        self.storage.worth["steps"] = MB
        await self.call("PUT", "/api/storage/settings", {"auto": False})
        for _ in range(4):
            self.storage.look_idle()
        self.assertIsNone(self.storage.job)
        await self.restart_keeps("auto", False)

    async def restart_keeps(self, name, value):
        await self.stop()
        await self.boot()
        self.assertEqual((await self.call("GET", "/api/storage"))["settings"][name], value)

    async def test_it_is_on_from_the_start_and_an_odd_setting_is_refused(self):
        self.assertTrue((await self.call("GET", "/api/storage"))["settings"]["auto"])
        for body in ({}, {"auto": "yes"}, {"other": 1}, {"limit_mb": 70}):
            await self.call("PUT", "/api/storage/settings", body, expect=400)
        for body in ({"limit": True}, {"limit_mb": 250}):
            await self.call("PUT", "/api/storage/settings", body, expect=409)


class IdleOlderTests(StorageCase):
    converted = False

    async def test_a_full_run_never_starts_by_itself(self):
        self.fill.empty_space(4)
        for _ in range(5):
            self.storage.look_idle()
        self.assertIsNone(self.storage.job)
        self.assertFalse(self.storage.due_before_upgrade())


class OwedTests(StorageCase):
    """A large write-ahead file was left behind."""

    async def leave(self):
        self.large_from(MB)
        self.db.autocheckpoint(0)
        self.fill.empty_space(5)
        self.assertTrue(self.storage.owed())
        self.db.one("PRAGMA journal_size_limit=%d" % (MB // 2))     # smaller than what counts as large, as always

    async def test_a_start_finishes_in_the_background(self):
        await self.leave()
        await self.stop()
        await self.boot()
        await self.job_done()
        self.assertFalse(self.storage.owed())
        self.assertEqual(self.db.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"], 1000)
        self.assertEqual(self.audit()[-1][1]["mode"], "finish")

    async def test_it_goes_on_while_programs_work_and_cannot_be_stopped(self):
        await self.leave()
        self.ctx.runtime.busy = [{"id": 1, "name": "Ada", "status": "working", "queued": 0}]
        self.storage.look_idle()
        self.assertEqual(self.storage.job.public()["stoppable"], False)
        await self.call("POST", "/api/storage/stop", expect=409)
        await self.job_done()
        self.assertFalse(self.storage.owed())

    async def test_an_active_upgrade_is_waited_for_and_does_not_count(self):
        await self.leave()
        self.storage.finish_pauses = ()
        with mock.patch.object(self.ctx.updates, "hold", lambda: "active"), mock.patch.object(self.ctx.updates, "active", lambda: True):
            self.storage.look_idle()
            await asyncio.sleep(0.3)
            self.assertTrue(self.storage.owed())
            self.assertIsNotNone(self.storage.job)
        await self.job_done()
        self.assertFalse(self.storage.owed())
        self.assertEqual([a for a, _ in self.audit()], ["storage.compact"])

    async def test_when_the_helper_always_fails_the_server_does_it(self):
        await self.leave()
        self.storage.finish_pauses = (0.01, 0.01, 0.01, 0.01)
        broken = self.tmp / "broken.py"
        broken.write_text("import sys; sys.exit(1)")
        started = []
        real = storagemod.Helper
        with mock.patch.object(storagemod, "HELPER", broken), \
                mock.patch.object(storagemod, "Helper", lambda argv: (started.append(1), real(argv))[1]):
            self.storage.look_idle()
            await self.job_done()
        self.assertEqual(len(started), 5)
        self.assertFalse(self.storage.owed())
        self.assertEqual([a for a, _ in self.audit()], ["storage.finish_failed", "storage.compact"])
        self.assertEqual(self.db.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"], 1000)

    async def test_a_helper_that_cannot_be_started_leaves_nothing_switched_off(self):
        self.storage._helper = None
        with mock.patch.object(storagemod, "Helper", side_effect=OSError("no more processes")), \
                self.assertLogs("cybertron.storage", "ERROR"):
            self.storage._begin_compact("full")
            result = await self.job_done()
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(self.storage.maintenance(), "")
        self.assertEqual(self.db.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"], 1000)

    async def test_a_start_with_a_small_file_switches_the_copying_on_again(self):
        self.db.autocheckpoint(0)
        self.storage.start()
        self.assertEqual(self.db.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"], 1000)

    async def test_nothing_else_starts_before_it_is_done(self):
        await self.leave()
        self.assertEqual(self.storage.why_not("steps"), storagemod.STILL_TIDYING)


if __name__ == "__main__":
    unittest.main()
