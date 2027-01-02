"""The admin features (SPEC section 13) together with Settings > Storage (SPEC 4.6): while the database is copied in one
go, every write would end that. So what they do by themselves waits, and nothing that happened meanwhile is lost."""

from __future__ import annotations

import asyncio
import json
import re
import unittest
from unittest import mock

from admin_link_support import paired
from cybertron import audit as auditmod
from cybertron import storage as storagemod
from cybertron.runtime import Runtime
from storage_support import StorageCase
from test_web_static import WEB, read


class TogetherCase(StorageCase):
    runtime = Runtime
    converted = False

    async def boot(self):
        await super().boot()
        self.admin = self.ctx.admin

    async def copy(self) -> None:
        """A copy is going on from here, until something ends it."""
        copying = self.holding_helper()
        await self.call("POST", "/api/storage/compact", expect=202)
        await copying()

    async def stop_copying(self) -> None:
        self.assertEqual(self.storage.job.stop, "")             # nothing has ended it until now
        await self.call("POST", "/api/storage/stop")
        self.assertEqual((await self.job_done())["outcome"], "stopped")

    def events(self, like: str) -> list[dict]:
        return self.db.q("SELECT * FROM admin_events WHERE title LIKE ? ORDER BY id", (like,))


class CopyTests(TogetherCase):
    async def test_the_admin_data_survives_the_copy(self):
        await self.call("POST", "/api/admin/rules", {"text": "Never delete anything outside Projects"})
        before = (self.db.q("SELECT * FROM admin_rules"), self.db.q("SELECT * FROM admin_events"))
        self.fill.empty_space(8)
        await self.call("POST", "/api/storage/compact", expect=202)
        self.assertEqual((await self.job_done())["outcome"], "done")
        self.assertEqual(self.db.q("SELECT * FROM admin_rules"), before[0])
        self.assertEqual(self.db.q("SELECT * FROM admin_events")[:len(before[1])], before[1])
        self.assertEqual(len(self.events("storage.compact")), 1)        # and the recorder knows of it

    async def test_events_are_kept_and_recorded_afterwards_with_their_time(self):
        await self.copy()
        self.assertIn("tidying", self.admin.may_start())
        self.assertFalse(self.admin.may_write())
        self.ctx.audit.log("system", "test.held", {"n": 1})
        self.admin.note("machine", run_id=None, program_id=None, job_id=1, what="queued", text="Held note")
        at = self.ctx.audit._held[-1][0][0]
        self.assertEqual(self.events("%eld%"), [])
        await asyncio.sleep(0.05)
        await self.stop_copying()
        self.assertEqual(sorted(e["title"] for e in self.events("%eld%")), ["Held note", "test.held"])
        self.assertEqual(self.events("test.held")[0]["at"], at)
        self.assertEqual(self.db.one("SELECT at FROM audit WHERE action='test.held'")["at"], at)
        self.admin.note("machine", run_id=None, program_id=None, job_id=1, what="queued", text="Later note")
        self.assertEqual(len(self.events("Later note")), 1)

    async def test_more_audit_entries_than_fit_in_memory_reach_the_recorder_too(self):
        await self.copy()
        with mock.patch.object(auditmod, "MAX_HELD", 3):
            for number in range(5):
                self.ctx.audit.log("system", "test.many", {"n": number})
        self.assertEqual((await self.job_done())["outcome"], "write")
        self.assertEqual([json.loads(e["detail"])["n"] for e in self.events("test.many")], [0, 1, 2, 3, 4])

    async def test_nothing_is_lost_when_the_server_stops_meanwhile(self):
        await self.copy()
        self.admin.note("machine", run_id=None, program_id=None, job_id=1, what="queued", text="Held note")
        await self.stop()
        await self.boot()
        self.assertEqual(len(self.events("Held note")), 1)

    async def test_the_loops_write_nothing(self):
        self.ctx.runtime.scheduler.now = None       # not used: only the admin features are looked at here
        program = self.fill.program("One")
        made = await self.call("POST", "/api/admin/triggers", {
            "kind": "schedule", "name": "Often", "task": "Look around.", "program_id": program, "config": {"schedule": "0 5 * * *"}}, expect=201)
        number = made["trigger"]["id"]
        await self.call("PUT", "/api/admin/triggers/%d" % number, {"enabled": True})
        await self.copy()
        for feature in (self.admin.triggers, self.admin.scorecards):
            feature._wake.set()
        self.admin.suggestions._due.add(program)
        await self.admin.suggestions.tick()
        self.admin.triggers._failed(self.db.one("SELECT * FROM admin_triggers WHERE id=?", (number,)), "No answer.")
        self.admin.recorder.prune()
        await asyncio.sleep(0.3)
        await self.stop_copying()

    async def test_a_result_that_comes_meanwhile_is_stored_afterwards(self):
        await self.copy()
        waiting = asyncio.ensure_future(self.admin.after_maintenance())
        await asyncio.sleep(0.3)
        self.assertFalse(waiting.done())
        await self.stop_copying()
        await asyncio.wait_for(waiting, 5)

    async def test_not_while_the_files_of_a_program_are_put_back(self):
        self.admin.snapshots._restoring[1] = asyncio.Event()
        self.assertIn("put back to a snapshot", (await self.call("GET", "/api/storage"))["cannot"]["compact"])
        await self.call("POST", "/api/storage/compact", expect=409)
        del self.admin.snapshots._restoring[1]
        self.assertEqual((await self.call("GET", "/api/storage"))["cannot"]["compact"], "")


class PhoneTests(TogetherCase):
    async def test_a_connected_phone_does_not_end_the_copy_but_its_kill_switch_does(self):
        phone, number = await paired(self)
        await self.copy()
        self.admin.devices._seen.clear()
        self.admin.devices._saw(number)             # what an open stream does
        self.assertIn("tidying", (await phone.call("GET", "/v1/alerts", expect=503))["error"])
        self.assertEqual(self.storage.job.stop, "")
        self.assertEqual((await phone.call("POST", "/v1/kill", {}))["kill"], True)
        self.assertEqual((await self.job_done())["outcome"], "write")
        self.assertEqual(self.db.get_setting("kill"), "1")
        self.assertEqual(len(self.events("Everything was stopped from the phone%")), 1)
        await phone.call("GET", "/v1/alerts")

    async def test_a_stranger_cannot_end_it(self):
        phone, _ = await paired(self)
        await self.copy()
        await phone.call("POST", "/v1/kill", {}, expect=401, token="1.wrong")
        await phone.call("POST", "/v1/pair", {"kind": "phone", "code": "X", "name": "Y"}, expect=503)
        await self.stop_copying()


class PageTests(unittest.TestCase):
    def test_both_kinds_of_information_buttons_have_their_own_styles(self):
        """web/js/info.js (Storage) and web/js/admin/common.js: with the same class, one would change the other."""
        admin = "".join(read(path) for path in sorted((WEB / "css").glob("admin*.css")))
        self.assertIsNone(re.search(r"\.info-(?:btn|panel)\b", admin))
        self.assertIn("'admin-info-btn'", read(WEB / "js" / "admin" / "common.js"))
        self.assertIn("'info-btn'", read(WEB / "js" / "info.js"))

    def test_storage_stands_next_to_the_admin_tabs(self):
        tabs = re.findall(r"\{ id: '([a-z-]+)', label:", read(WEB / "js" / "views" / "settings.js"))
        for name in ("storage", "recorder", "snapshots", "rules", "scorecards", "triggers", "machines", "phones", "suggestions", "audit", "updates"):
            self.assertEqual(tabs.count(name), 1, name)


if __name__ == "__main__":
    unittest.main()
