"""The choice "before anything leaves" and the approval card of a team's lead (outside.py): what needs a card, what can
never be always allowed, what happens when a closed program is opened, and what older versions leave behind."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mcp_runtime as M  # noqa: E402
import test_runtime_support as S  # noqa: E402

from cybertron import outside, programs, prompt, runtime, secret_requests, serialize, teams  # noqa: E402
from cybertron.api_util import ApiError  # noqa: E402
from cybertron.db import Database  # noqa: E402

CARD = {"action": "Publish the post", "content": "Line one\nLine two", "destination": "https://blog.example/new"}


def program(**over):
    row = {"slug": "scout", "approval_mode": "ask", "outside_cards": 1, "allowed_tools": "[]", "allow_sudo": 0,
           "allow_internet": 1, "local_network": None}
    row.update(over)
    return row


CLOSED = {"allow_internet": 0}


class DecisionTests(unittest.TestCase):
    def needs(self, name, args=None, **over):
        return runtime.needs_approval(program(**over), name, args or {})

    def test_what_can_leave_needs_a_card(self):
        acting = [("shell_exec", {"command": "ls"}), ("shell_background", {"command": "x"}), ("browser_click", {"ref": 1}),
                  ("browser_navigate", {"url": "https://a.example"}), ("desktop_windows", {"action": "close"})]
        for name, args in acting:
            with self.subTest(name):
                self.assertTrue(self.needs(name, args))
                self.assertFalse(self.needs(name, args, **CLOSED))
                self.assertTrue(self.needs(name, args, allow_internet=0, allow_sudo=1))
                self.assertTrue(self.needs(name, args, allow_internet=0, local_network='["192.168.1.20:80"]'))
                self.assertTrue(self.needs(name, args, allow_internet=None))             # in doubt
                self.assertTrue(self.needs(name, args, unsure_reach=True, **CLOSED))

    def test_mcp_always_needs_one(self):
        for over in ({}, CLOSED, {"allowed_tools": '["mcp__a__b"]'}):
            self.assertTrue(self.needs("mcp__a__b", **over))

    def test_a_request_with_a_secret_always_needs_one(self):
        self.assertEqual(outside.REQUEST_TOOL, secret_requests.NAME)
        grant = secret_requests.NAME + "@5-0a1b"
        for name in (secret_requests.NAME, grant):
            for over in ({}, CLOSED, {"allowed_tools": json.dumps([grant])}):
                self.assertTrue(self.needs(name, **over))
        self.assertFalse(outside.can_always(program(), secret_requests.NAME, {"url": "https://a.example"}))
        self.assertEqual(outside.kept_tools([grant, "browser_back"]), ["browser_back"])
        self.assertFalse(self.needs(grant, outside_cards=None, allowed_tools=json.dumps([grant])), "the choice \"ask\" is as before")

    def test_what_stays_inside_needs_none(self):
        for name, args in (("file_read", {"path": "/etc/x"}), ("file_write", {"path": "notes/a.md"}), ("memory_write", {}),
                           ("browser_snapshot", {}), ("desktop_screenshot", {}), ("browser_tabs", {"action": "list"}),
                           ("desktop_windows", {}), ("brain_search", {}), ("team_send", {})):
            with self.subTest(name):
                self.assertFalse(self.needs(name, args))

    def test_files_that_the_computer_runs_by_itself(self):
        for path in (".bashrc", "~/.config/autostart/x", "/home/program-scout/.profile", "bin/ls", "a/../../x", "/etc/cron.d/x",
                     "/home/program-other/a"):
            with self.subTest(path):
                self.assertTrue(self.needs("file_write", {"path": path}))
                self.assertFalse(self.needs("file_write", {"path": path}, **CLOSED))
        for path in ("a.txt", "~/a.txt", "/home/program-scout/a.txt", "/tmp/a.txt", ".cybertron/inbox/a.txt"):
            with self.subTest(path):
                self.assertFalse(self.needs("file_edit", {"path": path}))
                self.assertTrue(self.needs("file_edit", {"path": path}, command_servers=True))

    def test_always_allow_is_only_for_web_pages(self):
        every = '["shell_exec", "browser_navigate"]'
        self.assertTrue(self.needs("shell_exec", {"command": "x"}, allowed_tools=every))
        for url in ("https://a.example/x", "http://a.example", "a.example", "localhost:8080/x"):
            with self.subTest(url):
                self.assertFalse(self.needs("browser_navigate", {"url": url}, allowed_tools=every))
        for url in ("file:///tmp/a.html", "data:text/html,x", "data:1/", "javascript:x", "/tmp/a.html", "//tmp/a"):
            with self.subTest(url):
                self.assertTrue(self.needs("browser_navigate", {"url": url}, allowed_tools=every))

    def test_the_other_choices_are_as_before(self):
        for mode in ("auto", "ask"):
            row = program(approval_mode=mode, outside_cards=None, allowed_tools='["shell_background"]')
            for name, args in (("shell_exec", {}), ("file_write", {"path": "a"}), ("mcp__a__b", {}), ("browser_click", {})):
                self.assertEqual(runtime.needs_approval(row, name, args), mode == "ask", (mode, name))
            self.assertFalse(runtime.needs_approval(row, "shell_background", {}))
            self.assertTrue(outside.can_always(row, "shell_exec", {}))

    def test_what_others_read(self):
        self.assertEqual(serialize.approval_mode(program()), "outside")
        self.assertEqual(serialize.approval_mode(program(outside_cards=0)), "ask")
        self.assertEqual(teams._approval(program()), "ask")
        self.assertTrue(prompt.OUTSIDE_RULES % prompt.OUTSIDE_OPEN)

    def test_the_card(self):
        card, refused = outside.check_card({**CARD, "account": " a\nb ", "cost": "", "version": "\u202e2"})
        self.assertEqual((refused, card), ("", {**CARD, "account": "a b", "version": "2"}))
        for bad in ({**CARD, "content": " "}, {**CARD, "note": "x"}, {**CARD, "cost": 5}, {**CARD, "action": "x" * 201}):
            self.assertTrue(outside.check_card(bad)[1])


class RunTests(M.Case):
    template = {"team_id": 1, "template": "blog", "variant": "standard", "role": "lead", "lead": True}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.calls = []

        async def call_tool(slug, call_id, name, args=None, timeout=None):
            self.calls.append(name)
            return {"ok": True, "text": "done", "images": [], "meta": {}}
        patch = mock.patch.object(self.ctx.programd, "call_tool", call_tool)
        patch.start()
        self.addCleanup(patch.stop)

    async def made(self, name="Lead", lead=True, **over):
        return await self.ctx.programs.create(
            {"name": name, "provider_id": self.provider["id"], **over}, template={**self.template, "lead": lead})

    def script(self, *calls):
        self.stub.script += [{"tool_calls": [S.tool_call(name, args, "c%d" % i) for i, (name, args) in enumerate(calls)]},
                             {"content": "End."}]

    async def pending(self):
        await S.wait_until(lambda: self.ctx.db.q("SELECT id FROM approvals WHERE status='pending'"), 10)
        return self.ctx.db.one("SELECT * FROM approvals WHERE status='pending'")

    async def test_a_command_waits_and_cannot_be_always_allowed(self):
        made = await self.made()
        self.assertEqual(made["approval_mode"], "outside")
        self.script(("shell_exec", {"command": "curl a.example"}))
        await self.say(program=made, wait=False)
        row = await self.pending()
        self.assertEqual(self.calls, [])
        (shown,) = (await self.call("GET", "/api/state"))["pending_approvals"]
        self.assertIs(shown["can_always"], False)
        path = "/api/approvals/%d" % row["id"]
        refused = await self.call("POST", path, {"decision": "approve", "always": True}, expect=409)
        self.assertEqual(refused["code"], "never_always")
        self.assertEqual((self.calls, (await self.pending())["id"]), ([], row["id"]))       # it still waits
        await self.call("POST", path, {"decision": "approve"})
        await self.quiet(made)
        self.assertEqual(self.calls, ["shell_exec"])

    async def test_without_a_network_a_command_runs_at_once(self):
        made = await self.made(allow_internet=False)
        self.script(("shell_exec", {"command": "ls"}))
        await self.say(program=made)
        self.assertEqual((self.calls, self.ctx.db.q("SELECT id FROM approvals")), (["shell_exec"], []))

    async def test_in_doubt_about_the_network_it_asks(self):
        made = await self.made(allow_internet=False)
        self.ctx.programs._unsure.add((made["slug"], "allow_internet"))
        self.script(("shell_exec", {"command": "ls"}))
        await self.say(program=made, wait=False)
        row = await self.pending()
        await self.call("POST", "/api/approvals/%d" % row["id"], {"decision": "deny"})
        await self.quiet(made)
        self.assertEqual(self.calls, [])

    async def test_the_card_of_the_lead(self):
        made = await self.made(allow_internet=False)
        self.script((outside.CARD_TOOL, CARD))
        await self.say(program=made, wait=False)
        row = await self.pending()
        self.assertEqual((row["tool"], json.loads(row["args"])), (outside.CARD_TOOL, CARD))
        self.assertIn(outside.CARD_TOOL, self.offered())
        await self.call("POST", "/api/approvals/%d" % row["id"], {"decision": "approve", "always": True}, expect=409)
        await self.call("POST", "/api/approvals/%d" % row["id"], {"decision": "approve"})
        await self.quiet(made)
        (card,) = await self.tools(made)
        self.assertEqual((card["status"], card["result"]), ("ok", outside.CARD_APPROVED % CARD["action"]))

    async def test_only_a_lead_has_the_card(self):
        for other in (self.program, await self.made("Member", lead=False)):
            self.stub.script.append({"content": "End."})
            await self.say(program=other)
            self.assertNotIn(outside.CARD_TOOL, self.offered())

    async def test_a_template_program_never_acts_on_its_own(self):
        with self.assertRaises(ApiError) as caught:
            await self.made(approval_mode="auto")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "template_asks"))
        path = "/api/programs/%d" % (await self.made())["id"]
        self.assertEqual((await self.call("PUT", path, {"approval_mode": "auto"}, expect=409))["code"], "template_asks")
        for mode in ("ask", "outside"):
            self.assertEqual((await self.call("PUT", path, {"approval_mode": mode}))["program"]["approval_mode"], mode)

    async def test_the_choice_for_any_program(self):
        await self.call("PUT", self.url, {"allowed_tools": ["shell_exec", "browser_navigate"]})
        shown = (await self.call("PUT", self.url, {"approval_mode": "outside"}))["program"]
        self.assertEqual((shown["approval_mode"], shown["allowed_tools"], shown["template"]), ("outside", ["browser_navigate"], None))
        row = self.ctx.db.one("SELECT approval_mode, outside_cards FROM programs WHERE id=?", (self.program["id"],))
        self.assertEqual((row["approval_mode"], row["outside_cards"]), ("ask", 1))      # an older version reads "ask"
        shown = (await self.call("PUT", self.url, {"approval_mode": "auto"}))["program"]
        self.assertEqual(shown["approval_mode"], "auto")

    async def test_the_desktop_ends_before_the_network_opens(self):
        """What was started without a card must not be there when there is a way out."""
        made = await self.made(allow_internet=False)
        calls = self.ctx.gridctl.backend.calls
        before = len(calls)
        await self.call("PUT", "/api/programs/%d" % made["id"], {"allow_internet": True})
        order = [c[0] for c in calls[before:] if c[0] in ("desktop-stop", "program-internet", "desktop-start")]
        self.assertEqual(order, ["desktop-stop", "program-internet", "desktop-start"])

    def notices(self, made):
        return [r["content"] for r in self.ctx.db.q("SELECT content FROM messages WHERE program_id=? AND kind='notice'", (made["id"],))]

    async def test_ask_instead_ends_what_was_started_too(self):
        """Otherwise "ask" first and the network second would leave a job that nobody was asked about."""
        made = await self.made(allow_internet=False)
        calls = self.ctx.gridctl.backend.calls
        before = len(calls)
        await self.call("PUT", "/api/programs/%d" % made["id"], {"approval_mode": "ask"})
        self.assertEqual([c[0] for c in calls[before:] if c[0].startswith("desktop-")], ["desktop-stop", "desktop-start"])
        self.assertEqual(self.notices(made), [programs.CARDS_LEFT])

    async def test_the_notice_comes_also_when_the_desktop_was_off(self):
        made = await self.made(allow_internet=False)
        await self.ctx.programs.desktop_action(made["id"], "stop")
        calls = self.ctx.gridctl.backend.calls
        before = len(calls)
        await self.call("PUT", "/api/programs/%d" % made["id"], {"allow_internet": True})
        self.assertNotIn("desktop-start", [c[0] for c in calls[before:]])
        self.assertEqual(self.notices(made), [programs.NETWORK_OPENED_OFF])

    async def test_a_write_says_whether_the_user_was_asked(self):
        made = await self.made()
        sent = []

        async def call_tool(slug, call_id, name, args=None, timeout=None):
            sent.append(args)
            return {"ok": True, "text": "done", "images": [], "meta": {}}
        with mock.patch.object(self.ctx.programd, "call_tool", call_tool):
            self.script(("file_write", {"path": "a.txt", "content": "x"}), ("file_write", {"path": "~/.bashrc", "content": "x", "plain_only": True}))
            await self.say(program=made, wait=False)
            row = await self.pending()
            await self.call("POST", "/api/approvals/%d" % row["id"], {"decision": "approve"})
            await self.quiet(made)
        self.assertEqual(sent, [{"path": "a.txt", "content": "x", "plain_only": True}, {"path": "~/.bashrc", "content": "x"}])
        row = program(approval_mode="auto", outside_cards=0)
        self.assertEqual(outside.sent_args(row, "file_write", {"path": "a"}, False), {"path": "a"})
        self.assertEqual(outside.sent_args(program(**CLOSED), "file_write", {"path": "a"}, False), {"path": "a"})

    async def test_nothing_opens_when_the_desktop_does_not_stop(self):
        made = await self.made(allow_internet=False)
        backend = self.ctx.gridctl.backend
        backend.fail["desktop-stop"] = "no"
        before = len(backend.calls)
        await self.call("PUT", "/api/programs/%d" % made["id"], {"allow_internet": True}, expect=502)
        self.assertNotIn("program-internet", [c[0] for c in backend.calls[before:]])
        self.assertFalse(self.ctx.programs.get(made["id"])["allow_internet"])

    async def test_the_notice_comes_when_only_the_first_change_was_made(self):
        for off in (False, True):
            made = await self.made("Half %s" % off, allow_internet=False)
            if off:
                await self.ctx.programs.desktop_action(made["id"], "stop")
            backend = self.ctx.gridctl.backend
            backend.fail["program-internet"] = "no"
            await self.call("PUT", "/api/programs/%d" % made["id"], {"allow_sudo": True, "allow_internet": True}, expect=502)
            del backend.fail["program-internet"]
            shown = self.ctx.programs.get(made["id"])
            self.assertEqual((shown["allow_sudo"], shown["allow_internet"]), (True, False))
            self.assertEqual(self.notices(made), [programs.NETWORK_OPENED_OFF if off else programs.NETWORK_OPENED])

    def held_stop(self, then):
        """`then` runs while the desktop is being stopped."""
        run = self.ctx.gridctl.run

        async def slow(cmd, *args, **options):
            result = await run(cmd, *args, **options)
            if cmd == "desktop-stop":
                await then()
            return result
        return mock.patch.object(self.ctx.gridctl, "run", slow)

    async def test_the_last_choice_counts(self):
        made = await self.made(allow_internet=False)
        later = []

        async def choose_again():
            later.append(asyncio.ensure_future(self.ctx.programs.update(made["id"], {"approval_mode": "outside"})))
            await asyncio.sleep(0.05)
        with self.held_stop(choose_again):
            await self.ctx.programs.update(made["id"], {"approval_mode": "ask"})
            await later[0]
        self.assertEqual(self.ctx.programs.get(made["id"])["approval_mode"], "outside")

    async def test_an_upgrade_that_begins_meanwhile_stops_the_change(self):
        made = await self.made(allow_internet=False)
        frozen = []

        async def begin():
            frozen.append(True)
        with mock.patch.object(self.ctx.updates, "frozen", lambda: bool(frozen)), self.held_stop(begin):
            with self.assertRaises(ApiError):
                await self.ctx.programs.update(made["id"], {"approval_mode": "ask"})
        self.assertEqual(self.ctx.programs.get(made["id"])["approval_mode"], "outside")
        self.assertEqual(self.notices(made), [])


class OldDataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-outside-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "grid.db"

    def open(self):
        db = Database(self.path)
        self.addCleanup(db.close)
        return db

    def add(self, db, number, slug, mode="ask", outside_cards=None):
        db.x("INSERT INTO programs(id, slug, name, approval_mode, outside_cards, display, created_at) VALUES(?,?,?,?,?,?,?)",
             (number, slug, slug, mode, outside_cards, number, "t%d" % number))

    def test_what_an_older_version_left(self):
        db = self.open()
        self.add(db, 1, "plain", "auto")
        self.add(db, 2, "switched", "auto", 1)
        self.add(db, 3, "made", "auto")
        self.add(db, 4, "reused")
        for number, slug in ((3, "made"), (4, "gone"), (5, "deleted")):
            db.x("INSERT INTO team_template_programs(program_id, slug, created_at, team_id, lead) VALUES(?,?,?,1,1)",
                 (number, slug, "t%d" % number))
            db.x("INSERT INTO team_template_files(program_id, name) VALUES(?, 'TEAM.md')", (number,))
        self.assertFalse(outside.is_lead(db, 4))            # the id alone does not count
        db.close()
        db = self.open()
        self.assertEqual([(r["approval_mode"], r["outside_cards"]) for r in db.q("SELECT * FROM programs ORDER BY id")],
                         [("auto", None), ("ask", 1), ("ask", 1), ("ask", None)])
        for table in ("team_template_programs", "team_template_files"):
            self.assertEqual([r["program_id"] for r in db.q("SELECT program_id FROM " + table)], [3])
        self.assertTrue(outside.is_lead(db, 3))

    def test_a_database_without_the_column(self):
        db = self.open()
        self.add(db, 1, "old", "auto")
        db.x("ALTER TABLE programs DROP COLUMN outside_cards")
        db.close()
        row = self.open().one("SELECT * FROM programs")
        self.assertEqual((row["outside_cards"], serialize.approval_mode(row)), (None, "auto"))


if __name__ == "__main__":
    unittest.main()
