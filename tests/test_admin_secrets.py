"""The admin features (SPEC section 13) together with the stored secrets (section 15)."""

from __future__ import annotations

import asyncio
import json
from unittest import mock

from admin_runtime_support import RuntimeCase, tool_call, wait_until
from test_admin_devices import paired

from cybertron import runtime, secret_requests
from cybertron.admin import ask
from cybertron.secret_guard import Scrubber

CANARY = "-".join(("canary", "of", "the", "tests", "5801"))
PASSWORD = "-".join(("Pa55", "of", "the", "tests"))

LOCKED = "cybsec1:%s:%s" % ("0" * 16, "A" * 40)      # nobody has this key


class SecretTests(RuntimeCase):
    async def resource(self, **env):
        await self.call("PUT", self.url + "/resources", {"resources": [
            {"kind": "api", "name": "Thing", "location": "https://api.thing.example/v1", "env": env or {"THING_TOKEN": CANARY}}]})

    def kept(self, table: str) -> str:
        return json.dumps(self.ctx.db.q("SELECT * FROM " + table), default=str)

    async def test_a_rule_about_an_address_counts_for_requests_with_a_secret(self):
        await self.resource()
        await self.call("POST", "/api/admin/rules", {"text": "never visit thing.example"})
        call = {"resource": "Thing", "url": "/v1/items", "auth": {"type": "bearer", "variable": "THING_TOKEN"}}
        await self.say("look", {"tool_calls": [tool_call(secret_requests.NAME, call, "c1")]}, {"content": "I could not."})
        await self.quiet()
        answer = next(m for m in self.stub.requests[-1]["messages"] if m["role"] == "tool")
        self.assertIn("never visit thing.example", answer["content"])
        self.assertEqual(self.ctx.db.q("SELECT * FROM approvals"), [])
        program = self.ctx.db.one("SELECT * FROM programs")
        for name, url, action in (("Thing", "https://other.example/", "block"), ("Nothing", "/", "ask")):       # the address of the resource counts
            got = await self.admin.rules.decide(program, {}, secret_requests.NAME, {**call, "resource": name, "url": url}, None, self.admin.rules.rules())
            self.assertEqual(got.action, action, name)

    async def test_another_address_is_not_touched(self):
        await self.resource()
        await self.call("POST", "/api/admin/rules", {"text": "never visit other.example"})
        got = await self.admin.rules.decide(self.ctx.db.one("SELECT * FROM programs"), {}, secret_requests.NAME, {"resource": "Thing", "url": "/"}, None,
                                            self.admin.rules.rules())
        self.assertEqual(got.action, "")

    async def test_the_recorder_knows_a_part_of_a_secret(self):
        await self.resource(DATABASE_URL="postgres://worker:%s@db.thing.example/main" % PASSWORD)
        await self.say("go", {"content": "trying %s now" % PASSWORD, "tool_calls": [tool_call("shell_exec", {"command": "echo " + PASSWORD}, "c1")]},
                       {"content": "It was %s." % PASSWORD})
        await self.quiet()
        kept = self.kept("admin_events")
        self.assertNotIn(PASSWORD, kept)
        self.assertIn("[secret hidden]", kept)

    async def test_what_was_kept_before_is_cleaned(self):
        for sql in ("INSERT INTO admin_events(program_id, title, detail) VALUES(%d, ?, '{}')" % self.pid, "INSERT INTO admin_jobs(program_id, text) VALUES(%d, ?)" % self.pid,
                    "INSERT INTO admin_work(program_id, title) VALUES(%d, ?)" % self.pid, "INSERT INTO admin_trigger_runs(what) VALUES(?)",
                    "INSERT INTO admin_reviews(summary) VALUES(?)", "INSERT INTO admin_suggestions(reason) VALUES(?)", "INSERT INTO admin_scores(error) VALUES(?)"):
            self.ctx.db.x(sql, ("it was " + CANARY,))
        self.ctx.db.x("INSERT INTO admin_events(program_id, title, detail) VALUES(?, '', ?)", (self.pid, json.dumps({"text": CANARY})))
        await self.resource()
        tables = ("admin_events", "admin_jobs", "admin_work", "admin_trigger_runs", "admin_reviews", "admin_suggestions", "admin_scores")
        for _ in range(500):
            if not [t for t in tables if CANARY in self.kept(t)]:
                break
            await asyncio.sleep(0.02)
        self.assertEqual([t for t in tables if CANARY in self.kept(t) or "hidden]" not in self.kept(t)], [])

    async def test_a_job_that_waits_keeps_its_text_until_it_ends(self):
        for status in ("queued", "sent", "running", "done", None):
            self.ctx.db.x("INSERT INTO admin_jobs(program_id, title, text, status) VALUES(?, ?, ?, ?)", (self.pid, CANARY, "with " + CANARY, status))
        await self.resource()
        await wait_until(lambda: Scrubber(self.ctx.db, self.ctx.guard).done(), 10)
        rows = self.ctx.db.q("SELECT * FROM admin_jobs ORDER BY id")
        self.assertEqual([CANARY in row["text"] for row in rows], [True, True, True, False, False])
        for row in rows[:3]:
            self.admin.machines._end(row, "failed", error="no")
        self.assertNotIn(CANARY, self.kept("admin_jobs"))
        self.assertNotIn(CANARY, self.kept("admin_events"))

    async def test_a_phone_cannot_approve_what_it_does_not_see(self):
        phone, _ = await paired(self)
        await self.resource()
        await self.call("PUT", self.url, {"approval_mode": "ask"})
        await self.say("go", {"tool_calls": [tool_call("shell_exec", {"command": "echo " + CANARY})]}, {"content": "done"})
        await self.pending()
        found = (await phone.call("GET", "/v1/alerts"))["approvals"][0]
        self.assertNotIn(CANARY, json.dumps(found))
        self.assertTrue(found["cut"])
        await phone.call("POST", "/v1/approvals/%d" % found["id"], {"decision": "approve", "nonce": found["nonce"]}, expect=403)
        self.assertEqual(self.ran(), [])
        await phone.call("POST", "/v1/approvals/%d" % found["id"], {"decision": "deny", "nonce": found["nonce"]})

    async def test_a_job_for_another_computer_has_no_secret_in_it(self):
        await self.resource()
        program = self.ctx.db.one("SELECT * FROM programs")
        for args in ({"instructions": "log in with " + CANARY}, {"instructions": "log in", "title": CANARY}):
            got = await self.admin.machines.execute(program, "machine_job", args)
            self.assertFalse(got["ok"])
            self.assertIn("THING_TOKEN", got["text"])
        self.assertEqual(self.ctx.db.q("SELECT * FROM admin_jobs"), [])

    async def test_a_marker_in_a_path_is_refused(self):
        """The value would take its place after the rules and the user have judged the path."""
        await self.resource(DOCS_TOKEN="/home/prog/documents-of-the-tests")
        state = self.ctx.runtime
        for name, rest in (("file_write", {"content": "x"}), ("file_edit", {"old": "a", "new": "b"})):
            await self.call("PUT", self.url, {"approval_mode": "ask"})
            args = {"path": "[secret DOCS_TOKEN hidden]/a.txt", **rest}
            self.assertEqual(state._filled_in(self.pid, name, args), args)
            await self.say("go", {"tool_calls": [tool_call(name, args)]}, {"content": "done"})
            await self.quiet()
            answer = [m for m in self.stub.requests[-1]["messages"] if m["role"] == "tool"][-1]
            self.assertEqual(answer["content"], runtime.EDIT_THE_REST)
        self.assertEqual(self.ran(), [])
        self.assertEqual(self.ctx.db.q("SELECT * FROM approvals"), [])
        got = state._filled_in(self.pid, "file_edit", {"path": "a", "old": "[secret DOCS_TOKEN hidden]", "new": "[secret DOCS_TOKEN hidden]!"})
        self.assertEqual(got, {"path": "a", "old": "/home/prog/documents-of-the-tests", "new": "/home/prog/documents-of-the-tests!"})

    async def test_a_file_to_upload_whose_name_is_hidden_is_asked_about(self):
        await self.call("POST", "/api/admin/rules", {"text": "never read files in ~/private"})
        program = self.ctx.db.one("SELECT * FROM programs")
        for text, action in (("[secret DOCS_TOKEN hidden]", "ask"), ("hello", "")):
            got = await self.admin.rules.decide(program, {}, "browser_type", {"ref": 1, "text": text}, None, self.admin.rules.rules())
            self.assertEqual(got.action, action, text)

    async def test_a_phone_also_sees_names_that_are_not_ascii(self):
        from cybertron.admin import phones
        for name in ("KEY", "SCHL\u00dcSSEL"):
            self.assertTrue(phones.MARKER.search(json.dumps({"command": "echo [secret %s hidden]" % name}, ensure_ascii=False)), name)
        row = {"id": 1, "program_id": self.pid, "tool": "shell_exec", "args": {"command": "echo [secret SCHL\u00dcSSEL hidden]"}}
        self.assertTrue(self.admin.phones._approval(row)["cut"])

    async def test_only_work_that_needs_a_locked_key_waits(self):
        self.assertEqual(ask.program_locked(self.ctx, self.pid), "")
        self.assertEqual(ask.locked({"base_url": "http://a", "api_key": "plain"}), "")
        for row in ({"api_key": LOCKED}, {"headers": json.dumps({"X-Key": LOCKED})}):
            self.assertIn("locked", ask.locked({"base_url": "http://a", **row}))
        trigger = self.ctx.db.x("INSERT INTO admin_triggers(name, kind, program_id, task, config, state, enabled, per_hour, per_day, created_at) "
                                "VALUES('T', 'form', ?, 'look', '{}', '{}', 1, 5, 5, '')", (self.pid,))
        self.ctx.db.x("INSERT INTO admin_trigger_runs(trigger_id, at, what, data, status, error) VALUES(?, '2999-01-01T00:00:00Z', 'x', '', 'waiting', '')", (trigger,))
        with mock.patch.object(ask, "provider_of", return_value=({"base_url": "http://a", "api_key": LOCKED}, "m")):
            await self.admin.triggers._start_waiting()
            self.assertIn("locked", self.ctx.db.one("SELECT error FROM admin_trigger_runs")["error"])
            self.assertEqual(self.ctx.db.one("SELECT status FROM admin_trigger_runs")["status"], "waiting")
            await self.call("POST", "/api/admin/suggestions/review", {"program_id": self.pid}, expect=409)
            self.assertFalse(self.admin.machines.worker._ready({"on": True, "program_id": self.pid}))
        self.assertTrue(self.admin.machines.worker._ready({"on": True, "program_id": self.pid}))
        self.assertEqual(self.admin.may_start(), "")
