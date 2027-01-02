"""Team templates over HTTP (server/cybertron/team_templates.py, api_templates.py): making a team and what happens when
that does not work, the user's own version of the files, the fit check, the test drive, and the instructions of a
program. The library itself: test_team_library.py. What such a program may do on its own: test_outside_cards.py."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import ROOT, FakeRuntime, Harness  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))
import aiohttp  # noqa: E402
import mock_llm  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cybertron import programs, team_library, team_templates, teams  # noqa: E402
from cybertron.app import create_app  # noqa: E402
from cybertron.brain import BUDGET_CHARS, IDENTITY  # noqa: E402
from cybertron.gridctl import GridctlError  # noqa: E402
from cybertron.llm import LLMError, ProviderConfig  # noqa: E402

SALES = {"lead": "sales/sales-lead.large.md", "small": "sales/sales-lead.small.md", "rules": "sales/team-rules.md"}


def fake_key():
    return "-".join(["made", "up", "key", "for", "tests"])


async def until(predicate, timeout=10.0):
    end = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("it did not happen in time")
        await asyncio.sleep(0.005)


class TemplateCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for name, value in (("WAIT_SECONDS", 0.01), ("CLOSE_SECONDS", 0.05), ("TRIAL_LOOK_SECONDS", 0.01)):
            patch = mock.patch.object(team_templates, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(self.h.close)
        self.use(self.h.ctx, self.h.call)

    def use(self, ctx, call):
        self.ctx, self.db, self.service, self.call = ctx, ctx.db, ctx.templates, call
        self.create = ctx.gridctl.backend.run       # before a test puts something in front of it

    async def start_team(self, template="sales", variant="small", expect=202, **over):
        out = await self.call("POST", f"/api/templates/{template}/teams", {"variant": variant, **over}, expect=expect)
        return out["team"] if expect == 202 else out

    async def finished(self, team):
        await until(lambda: self.service._task.done())
        return next(t for t in (await self.call("GET", "/api/templates/teams"))["teams"] if t["id"] == team["id"])

    async def make(self, *args, **over):
        team = await self.finished(await self.start_team(*args, **over))
        self.assertEqual(team["state"], "ready", team["detail"])
        return team

    async def programs(self):
        return (await self.call("GET", "/api/programs"))["programs"]

    async def units(self):
        return {u["id"]: u for u in (await self.call("GET", "/api/teams"))["units"]}

    def before(self, command, act):
        """``act(number)`` runs before the n-th gridctl command of this kind, which then goes on."""
        backend, run, seen = self.ctx.gridctl.backend, self.create, []

        async def front(cmd, args, stdin):
            if cmd == command:
                seen.append(args)
                result = act(len(seen))
                if asyncio.iscoroutine(result):
                    await result
            return await run(cmd, args, stdin)
        backend.run = front
        return seen

    def freeze(self, on):
        for owner, name in ((self.ctx.updates, "frozen"), (self.ctx.updates, "active"), (self.ctx.gridctl, "frozen")):
            setattr(owner, name, lambda: on)

    def nothing_left(self):
        self.assertEqual(self.db.q("SELECT id FROM programs"), [])
        for table in ("team_template_programs", "team_template_files", "team_units", "team_members"):
            self.assertEqual(self.db.q(f"SELECT * FROM {table}"), [], table)

    def audit(self, prefix="template."):
        return [(r["action"], r["detail"]) for r in self.db.q("SELECT action, detail FROM audit ORDER BY id") if r["action"].startswith(prefix)]

    def newer_library(self, path, text):
        """The library as it is after an upgrade that brought another text for one file."""
        newer = copy.copy(team_library.load())
        newer._texts = {**newer._texts, path: text}
        newer._files = {**newer._files, path: {"sha256": hashlib.sha256(text.encode()).hexdigest(), "size": len(text.encode())}}
        self.service.load = lambda: newer


class GalleryTests(TemplateCase):
    async def test_the_overview(self):
        out = await self.call("GET", "/api/templates")
        self.assertIsNone(out["problem"])
        self.assertEqual((len(out["teams"]), len(out["groups"])), (15, 4))
        self.assertEqual(out["programs"], {"free": 64, "max": 64})
        self.assertEqual(out["hooks"], {"code_tab": {"available": True, "teams": ["software-engineering"], "roles": {
            "software-engineering": ["coder", "qa-tester", "code-reviewer", "security-reviewer", "release-engineer"]}}})
        self.assertEqual(set(out["signature"]), {"state", "text", "fingerprint"})
        sales = next(t for t in out["teams"] if t["id"] == "sales")
        self.assertEqual((sales["counts"], sales["edited"], sales["in_use"]), ({"large": 5, "small": 3}, 0, 0))
        self.assertEqual(sales["fit"], {"large": "none", "small": "none"})
        self.assertEqual([r["variants"] for r in sales["roles"] if r["lead"]], [["large", "small"]])
        await self.h.make_provider(context_tokens=200000)
        sales = next(t for t in (await self.call("GET", "/api/templates"))["teams"] if t["id"] == "sales")
        self.assertEqual(sales["fit"], {"large": "good", "small": "good"})

    async def test_a_damaged_library_offers_nothing(self):
        bad = team_library.Library({"state": "bad", "text": "Damaged.", "fingerprint": None}, problem="Damaged. Repair it.")
        team = await self.make()
        self.service.load = lambda: bad
        with self.assertLogs("cybertron.templates", "ERROR"):
            out = await self.call("GET", "/api/templates")
        self.assertEqual((out["problem"], out["teams"], out["signature"]["state"]), ("Damaged. Repair it.", [], "bad"))
        self.assertEqual((await self.start_team(expect=409))["error"], "Damaged. Repair it.")
        await self.call("GET", "/api/templates/file?path=" + SALES["lead"], expect=409)
        # What was made before still works, without a default.
        lead = team["program_ids"][0]
        found = await self.call("GET", f"/api/programs/{lead}/instructions/{IDENTITY}")
        self.assertEqual((found["default"], found["state"], found["default_changed"]), (None, "default", False))
        await self.call("POST", f"/api/programs/{lead}/instructions/{IDENTITY}/reset", {}, expect=409)

    async def test_needs_the_header_of_the_page(self):
        await self.call("POST", "/api/templates/sales/teams", {"variant": "small"}, headers={}, expect=403)
        self.nothing_left()


class MakingTests(TemplateCase):
    async def test_every_team_in_both_versions(self):
        library = team_library.load()
        self.assertEqual(len(library.teams), 15)
        labels = {g["id"]: g["label"] for g in library.groups}
        for template, kind in library.teams.items():
            for variant in ("large", "small"):
                with self.subTest(template=template, variant=variant):
                    optional = [r["id"] for r in kind["roles"] if r["optional"] and r[variant]]
                    roles = [r for r in kind["roles"] if r[variant]]
                    team = await self.make(template, variant, optional=optional)
                    self.assertEqual((team["done"], team["total"], len(team["program_ids"])), (len(roles),) * 3)
                    rows = {p["template"]["role"]: p for p in await self.programs()}
                    self.assertEqual(set(rows), {r["id"] for r in roles})
                    for role in roles:
                        program = rows[role["id"]]
                        self.assertEqual(program["name"], team_library.program_name(kind, role))
                        self.assertEqual((program["role"], program["approval_mode"], program["allow_internet"], program["allow_sudo"]),
                                         (role["summary"], "outside", kind["internet"], False))
                        self.assertEqual((self.service.made(program["id"]), self.service.is_lead(program["id"])), (True, role["lead"]))
                        files = {f["name"]: f for f in self.ctx.brain.list(program["id"])}
                        self.assertEqual(len(files), 5)         # its role, two kinds of rules, the team, and its memory
                        self.assertEqual({f["mode"] for f in files.values()}, {"always"})
                        self.assertLess(self.ctx.brain.always_chars(program["id"]), BUDGET_CHARS)
                        self.assertEqual(self.ctx.brain.read(program["id"], IDENTITY), library.text(role[variant]))
                        own = self.ctx.brain.read(program["id"], team_templates.TEAM_FILE)
                        for other in rows.values():
                            self.assertIn("**%s**" % other["name"], own)
                        self.assertEqual("only one with the tool `approval_card`" in own, role["lead"])
                        states = (await self.call("GET", f"/api/programs/{program['id']}/instructions"))["files"]
                        self.assertEqual([(f["state"], f["default_changed"]) for f in states], [("default", False)] * 4)
                    units = await self.units()
                    unit = units[team["unit_id"]]
                    lead = next(rows[r["id"]]["id"] for r in roles if r["lead"])
                    self.assertEqual((unit["name"], unit["manager_id"], unit["template"]), (kind["name"], lead, "managers"))
                    self.assertEqual(set(unit["member_ids"]), set(team["program_ids"]) - {lead})
                    self.assertEqual((units[unit["parent_id"]]["name"], units[unit["parent_id"]]["manager_id"]), (labels[kind["group"]], None))
                    for program_id in team["program_ids"]:
                        await self.ctx.programs.delete(program_id)
                    await self.call("POST", "/api/teams/changes", {"revision": teams.revision(self.db), "changes": [
                        {"op": "unit.delete", "id": unit["id"]}]})
        self.assertEqual(self.db.q("SELECT * FROM team_template_programs"), [])
        self.assertFalse(teams.enabled(self.db))        # making teams switches no messages on
        self.assertEqual((await self.call("GET", "/api/templates/teams"))["teams"], [])

    async def test_the_second_team_gets_a_number(self):
        first = await self.make("sales", "large")
        second = await self.make("sales", "small")
        self.assertEqual((first["name"], second["name"]), ("Sales", "Sales 2"))
        names = {p["id"]: p["name"] for p in await self.programs()}
        self.assertEqual({names[i] for i in second["program_ids"]}, {"Sales Lead 2", "Sales Outreach Writer 2", "Sales Checker 2"})
        units = await self.units()
        self.assertEqual(units[first["unit_id"]]["parent_id"], units[second["unit_id"]]["parent_id"])
        named = await self.make(name="Big accounts", place=None)
        self.assertEqual(named["name"], "Big accounts")
        self.assertIsNone((await self.units())[named["unit_id"]]["parent_id"])
        below = await self.make("marketing", name="Ads", place=named["unit_id"])
        self.assertEqual((await self.units())[below["unit_id"]]["parent_id"], named["unit_id"])
        self.assertEqual([t["id"] for t in self.service.find_teams("sales")], [named["id"], second["id"], first["id"]])
        sales = next(t for t in (await self.call("GET", "/api/templates"))["teams"] if t["id"] == "sales")
        self.assertEqual(sales["in_use"], 3)

    async def test_choices(self):
        one = await self.h.make_provider()
        two = await self.h.make_provider(name="Local")
        team = await self.make(internet=True, resources={
            "default": {"provider_id": one["id"], "model": "big"},
            "roles": {"checker": {"provider_id": two["id"], "model": None}, "outreach-writer": {"provider_id": None, "model": "fast"}}})
        rows = {p["template"]["role"]: p for p in await self.programs()}
        self.assertEqual({role: (p["provider_id"], p["model"]) for role, p in rows.items()}, {
            "sales-lead": (one["id"], "big"), "checker": (two["id"], None), "outreach-writer": (one["id"], "fast")})
        self.assertTrue(all(p["allow_internet"] for p in rows.values()))
        self.assertEqual(rows["sales-lead"]["template"], {"id": "sales", "role": "sales-lead", "variant": "small", "team_id": team["id"], "lead": True})
        self.assertEqual(self.audit(), [("template.team_create", self.audit()[0][1])])

    async def test_what_is_refused(self):
        for body, status in ((dict(variant="medium"), 400), (dict(optional=["messaging-engineer"]), 400), (dict(optional="x"), 400),
                             (dict(resources=[]), 400), (dict(resources={"default": {"provider_id": 99}}), 400),
                             (dict(resources={"roles": {"nobody": {}}}), 400), (dict(resources={"roles": []}), 400),
                             (dict(place="top"), 400), (dict(place=True), 400), (dict(place=99), 404), (dict(name="x" * 61), 400),
                             (dict(name=7), 400), (dict(internet="yes"), 400)):
            with self.subTest(body=body):
                self.assertTrue((await self.start_team(expect=status, **body))["error"])
        await self.call("POST", "/api/templates/gardening/teams", {"variant": "small"}, expect=404)
        self.nothing_left()
        self.assertEqual(self.audit(), [])

    async def test_one_at_a_time(self):
        gate = asyncio.Event()
        self.before("program-create", lambda n: gate.wait() if n == 2 else None)
        team = await self.start_team()
        self.assertEqual((team["state"], team["done"], team["total"]), ("making", 0, 3))
        await until(lambda: self.service.teams()[0]["done"] == 1)
        self.assertEqual(self.service.teams()[0]["current"], "Sales Outreach Writer")
        self.assertIn("Another team", (await self.start_team("marketing", expect=409))["error"])
        gate.set()
        self.assertEqual((await self.finished(team))["state"], "ready")

    async def test_a_full_grid(self):
        with mock.patch.object(team_templates, "MAX_PROGRAMS", 2):
            out = await self.start_team("sales", "large", expect=409)
            self.assertIn("needs 5 programs, and the grid has room for 2 more", out["error"])
            self.assertEqual((await self.call("POST", "/api/templates/sales/fit", {"variant": "small"}))["programs"],
                             {"needed": 3, "free": 2, "ok": False})
        # It fills up meanwhile.
        with mock.patch.object(programs, "MAX_PROGRAMS", 2):
            team = await self.finished(await self.start_team())
        self.assertEqual(team["state"], "failed")
        self.assertIn("The grid is full", team["detail"])
        self.nothing_left()

    async def test_no_room_for_a_unit(self):
        with mock.patch.object(teams, "MAX_UNITS", 1):
            self.assertIn("at most 1 units", (await self.start_team(expect=409))["error"])
        # It fills up meanwhile: the unit of the group goes again with the one of the team.
        def act(n):
            if n == 3:
                patch = mock.patch.object(teams, "MAX_UNITS", 1)
                patch.start()
                self.addCleanup(patch.stop)
        self.before("program-create", act)
        team = await self.finished(await self.start_team())
        self.assertEqual(team["state"], "failed")
        self.nothing_left()

    async def test_hooks(self):
        seen = []

        async def later(ctx, team):
            seen.append(("later", team["id"]))

        def broken(ctx, team):
            raise RuntimeError("no")
        with mock.patch.object(team_templates, "CREATED_HOOKS", [broken, lambda ctx, team: seen.append((ctx is self.ctx, team["state"])), later]):
            with self.assertLogs("cybertron.templates", "ERROR"):
                team = await self.make()
        self.assertEqual(seen, [(True, "ready"), ("later", team["id"])])


class TroubleTests(TemplateCase):
    @staticmethod
    def fails_at(number):
        def act(n):
            if n == number:
                raise GridctlError("gridctl program-create failed: no space left on the disk")
        return act

    async def test_a_failure_in_the_middle_leaves_nothing(self):
        self.before("program-create", self.fails_at(3))
        team = await self.finished(await self.start_team())
        self.assertEqual((team["state"], team["program_ids"], team["unit_id"]), ("failed", [], None))
        self.assertIn("Sales Checker could not be made", team["detail"])
        self.assertIn("no space left on the disk", team["detail"])
        self.assertIn("removed again.", team["detail"])
        self.assertNotIn("gridctl", team["detail"])
        self.nothing_left()
        self.assertEqual(self.ctx.gridctl.backend.programs, {})
        self.ctx.gridctl.backend.run = self.create
        self.assertEqual((await self.make())["name"], "Sales")          # and it can be tried again

    async def test_a_program_with_a_message_is_kept(self):
        async def act(n):
            if n == 3:
                lead = self.db.one("SELECT id FROM programs WHERE name='Sales Lead'")["id"]
                await self.call("POST", f"/api/programs/{lead}/messages", {"text": "Hello"}, expect=None)
                self.assertTrue(self.db.one("SELECT id FROM messages WHERE program_id=?", (lead,)))
                raise GridctlError("gridctl program-create failed: broken")
        self.before("program-create", act)
        team = await self.finished(await self.start_team())
        self.assertEqual([p["name"] for p in await self.programs()], ["Sales Lead"])
        self.assertEqual((team["state"], len(team["program_ids"])), ("failed", 1))
        self.assertIn("already written to Sales Lead, so it was kept", team["detail"])
        self.assertEqual(self.db.q("SELECT * FROM team_units"), [])

    async def test_a_program_that_cannot_be_removed_is_named(self):
        self.before("program-create", self.fails_at(2))
        self.ctx.gridctl.backend.fail["program-delete"] = "busy"
        team = await self.finished(await self.start_team())
        self.assertEqual(team["state"], "failed")
        self.assertIn("Sales Lead could not be removed", team["detail"])
        self.assertEqual(len(await self.programs()), 1)

    async def test_a_program_that_the_user_deletes_meanwhile(self):
        async def act(n):
            if n == 3:
                await self.ctx.programs._take_down(self.db.one("SELECT * FROM programs WHERE name='Sales Outreach Writer'"), None)
        # Past the lock of gridctl, which the third program holds.
        gridctl = self.ctx.gridctl
        run = gridctl.run

        async def no_lock(cmd, *args, stdin=None):
            return await (self.create(cmd, tuple(map(str, args)), stdin) if cmd == "program-delete" else run(cmd, *args, stdin=stdin))
        gridctl.run = no_lock
        self.before("program-create", act)
        team = await self.finished(await self.start_team())
        self.assertEqual(team["state"], "failed")
        self.assertIn("Sales Outreach Writer was deleted", team["detail"])
        self.nothing_left()

    async def test_the_chosen_unit_goes_meanwhile(self):
        made = await self.call("POST", "/api/teams/changes", {"revision": 0, "changes": [{"op": "unit.add", "name": "EMEA"}]})
        unit = made["created"]["unit_ids"][0]
        self.before("program-create", lambda n: self.ctx.teams.change({
            "revision": teams.revision(self.db), "changes": [{"op": "unit.delete", "id": unit}]}) if n == 2 else None)
        team = await self.make(place=unit)
        self.assertIn("deleted meanwhile", team["detail"])
        self.assertIsNone((await self.units())[team["unit_id"]]["parent_id"])

    async def test_an_upgrade_holds_it_up_and_then_it_goes_on(self):
        calls = self.before("program-create", lambda n: self.freeze(True) if n == 2 else None)
        team = await self.start_team()
        await until(lambda: len(calls) == 2)
        await asyncio.sleep(0.1)
        self.assertEqual((len(calls), self.service.teams()[0]["state"]), (2, "making"))
        second = self.db.one("SELECT id FROM programs ORDER BY id DESC LIMIT 1")["id"]
        self.assertEqual(self.db.q("SELECT * FROM team_template_files WHERE program_id=?", (second,)), [])     # nothing is written
        self.freeze(False)
        self.assertEqual((await self.finished(team))["state"], "ready")
        self.assertEqual(len(await self.programs()), 3)

    async def test_gridctl_notices_the_upgrade_first(self):
        """The freeze began between our look and the command: nothing was made, and it is tried again."""
        real = self.ctx.gridctl.run
        seen = []

        async def run(cmd, *args, stdin=None):
            if cmd == "program-create":
                seen.append(args)
                if len(seen) == 2:
                    self.ctx.gridctl.frozen = lambda: True
                    try:
                        return await real(cmd, *args, stdin=stdin)
                    finally:
                        self.ctx.gridctl.frozen = lambda: False
            return await real(cmd, *args, stdin=stdin)
        self.ctx.gridctl.run = run
        await self.make()
        self.assertEqual(len(seen), 4)

    async def test_a_failure_during_an_upgrade_is_tried_again(self):
        def act(n):
            if n == 3:
                self.freeze(True)
                raise GridctlError("gridctl program-create failed: broken")
        self.before("program-create", act)
        team = await self.start_team()
        await until(lambda: self.ctx.updates.frozen())
        await asyncio.sleep(0.1)
        self.assertEqual((len(self.db.q("SELECT id FROM programs")), self.service.teams()[0]["state"]), (2, "making"))
        self.ctx.gridctl.backend.run = self.create
        self.freeze(False)
        # It looked like the upgrade's doing, so the third one was tried again, and this time it worked.
        self.assertEqual((await self.finished(team))["state"], "ready")

    async def test_nothing_starts_while_an_upgrade_waits_or_runs(self):
        self.freeze(True)
        await self.start_team(expect=409)
        await self.call("POST", "/api/templates/sales/trial", {"variant": "small", "request": "x"}, expect=409)
        self.freeze(False)
        self.ctx.updates.hold = lambda: "An upgrade is about to start."
        self.assertEqual((await self.start_team(expect=409))["error"], "An upgrade is about to start.")
        self.nothing_left()

    async def test_the_kill_switch_starts_no_program(self):
        """Making a program runs no model, so as with a single program the kill switch does not forbid it."""
        await self.call("POST", "/api/kill", {"on": True})
        await self.make()
        self.assertEqual([c for c in self.h.runtime.calls if c[0] == "submit"], [])

    async def restart(self):
        """The server ends, and another one starts on the same data."""
        await self.h.client.close()
        app = create_app(data_dir=self.h.data, web_dir=self.h.tmp / "web", novnc_dir=self.h.tmp / "novnc", fake=True,
                         runtime_factory=FakeRuntime, auth_mode="none")
        # The machine is the same one: it still has every account that was made.
        app["ctx"].gridctl.backend.programs.update(self.ctx.gridctl.backend.programs)
        return app

    async def begin(self, app):
        self.h.app, self.h.ctx = app, app["ctx"]
        self.h.client = TestClient(TestServer(app), cookie_jar=aiohttp.CookieJar(unsafe=True))
        await self.h.client.start_server()
        self.use(self.h.ctx, self.h.call)

    async def stuck(self):
        """A team of which the third program never gets finished."""
        self.before("program-create", lambda n: asyncio.Event().wait() if n == 3 else None)
        team = await self.start_team()
        await until(lambda: len(self.db.q("SELECT id FROM programs")) == 3)
        return team

    async def test_a_restart_in_the_middle(self):
        team = await self.stuck()
        await self.begin(await self.restart())
        team = await self.finished(team)
        self.assertEqual(team["state"], "failed")
        self.assertIn("server was restarted", team["detail"])
        self.nothing_left()
        self.assertEqual([d for d in (self.h.data / "programs").iterdir()], [])
        self.assertEqual(self.ctx.gridctl.backend.programs, {})
        self.assertEqual((await self.make())["name"], "Sales")

    async def test_root_finishes_an_account_after_the_server_has_gone(self):
        """The server cannot end a process of root. The next start has to know about that account."""
        team = await self.stuck()
        slug = self.db.one("SELECT slug FROM programs ORDER BY id DESC LIMIT 1")["slug"]
        app = await self.restart()
        backend = app["ctx"].gridctl.backend
        self.assertNotIn(slug, backend.programs)
        await backend.run("program-create", (slug, "3"), None)
        await self.begin(app)
        self.assertEqual((await self.finished(team))["state"], "failed")
        self.nothing_left()
        self.assertEqual(self.ctx.gridctl.backend.programs, {})

    async def test_no_program_is_begun_while_the_server_closes(self):
        gate = asyncio.Event()
        calls = self.before("program-create", lambda n: gate.wait() if n == 2 else None)
        team = await self.start_team()
        await until(lambda: len(calls) == 2)
        service = self.service

        async def let_go():
            await until(lambda: service._closing)
            gate.set()

        opener = asyncio.ensure_future(let_go())
        with mock.patch.object(team_templates, "CLOSE_SECONDS", 5):
            app = await self.restart()
        await opener
        self.assertEqual(len(calls), 2)
        await self.begin(app)
        self.assertEqual((await self.finished(team))["state"], "failed")
        self.nothing_left()
        self.assertEqual(self.ctx.gridctl.backend.programs, {})

    async def test_a_restart_during_an_upgrade_waits_with_the_removal(self):
        team = await self.stuck()
        app = await self.restart()
        self.ctx = app["ctx"]
        self.freeze(True)
        await self.begin(app)
        await asyncio.sleep(0.1)
        self.assertEqual(self.service.teams()[0]["state"], "making")
        self.assertGreaterEqual(len(self.db.q("SELECT id FROM programs")), 2)
        self.freeze(False)
        self.assertEqual((await self.finished(team))["state"], "failed")
        self.nothing_left()

    async def test_a_finished_team_survives_a_restart(self):
        team = await self.make()
        await self.begin(await self.restart())
        self.assertIsNone(self.service._task)
        self.assertEqual((await self.call("GET", "/api/templates/teams"))["teams"], [team])


class EditTests(TemplateCase):
    async def get(self, path):
        return await self.call("GET", "/api/templates/file?path=" + path)

    async def put(self, path, content, expect=200):
        return await self.call("PUT", "/api/templates/file", {"path": path, "content": content}, expect=expect)

    async def test_an_edit_counts_for_the_next_team_only(self):
        before = await self.make()
        default = (await self.get(SALES["small"]))["default"]
        out = await self.put(SALES["small"], "# My own lead\r\nBe kind.\n")
        self.assertEqual((out["content"], out["default"], out["edited"], out["default_changed"]),
                         ("# My own lead\nBe kind.\n", default, True, False))
        files = (await self.call("GET", "/api/templates/sales/files?variant=small"))["files"]
        self.assertEqual([(f["path"], f["size"]) for f in files if f["edited"]], [(SALES["small"], len(out["content"]))])
        self.assertEqual({f["kind"] for f in files}, {"role", "team", "common"})
        after = await self.make()
        self.assertEqual(self.ctx.brain.read(before["program_ids"][0], IDENTITY), default)
        self.assertEqual(self.ctx.brain.read(after["program_ids"][0], IDENTITY), out["content"])
        states = (await self.call("GET", f"/api/programs/{after['program_ids'][0]}/instructions"))["files"]
        self.assertEqual([f["state"] for f in states], ["edited", "default", "default", "default"])
        self.assertEqual(next(t["edited"] for t in (await self.call("GET", "/api/templates"))["teams"] if t["id"] == "sales"), 1)
        self.assertNotIn("Be kind", json.dumps(self.audit()))

    async def test_an_edit_survives_a_changed_library(self):
        await self.put(SALES["small"], "mine")
        self.newer_library(SALES["small"], "the newer default\n")
        out = await self.get(SALES["small"])
        self.assertEqual((out["content"], out["default"], out["edited"], out["default_changed"]), ("mine", "the newer default\n", True, True))
        self.assertTrue((await self.put(SALES["small"], "mine 2"))["default_changed"])       # until it is taken over
        out = await self.call("POST", "/api/templates/file/reset", {"path": SALES["small"]})
        self.assertEqual((out["content"], out["edited"], out["default_changed"], out["updated_at"]), ("the newer default\n", False, False, None))
        self.assertEqual(self.db.q("SELECT * FROM team_template_edits"), [])

    async def test_the_default_text_is_no_edit(self):
        default = (await self.get(SALES["rules"]))["default"]
        await self.put(SALES["rules"], "mine")
        self.assertFalse((await self.put(SALES["rules"], default.replace("\n", "\r\n")))["edited"])
        self.assertEqual(self.db.q("SELECT * FROM team_template_edits"), [])

    async def test_research_notes_are_never_served(self):
        for team in (await self.call("GET", "/api/templates"))["teams"]:
            path = team["id"] + "/sources.md"
            await self.call("GET", "/api/templates/file?path=" + path, expect=404)
            await self.put(path, "x", expect=404)
            await self.call("POST", "/api/templates/file/reset", {"path": path}, expect=404)
            for variant in ("large", "small"):
                files = (await self.call("GET", f"/api/templates/{team['id']}/files?variant={variant}"))["files"]
                self.assertEqual([f["path"] for f in files if "sources" in f["path"] or f["kind"] not in ("role", "team", "common")], [])

    async def test_what_is_refused(self):
        await self.put(SALES["rules"], "x" * 40_001, expect=400)
        await self.put(SALES["rules"], "  \n", expect=400)
        await self.put(SALES["rules"], None, expect=400)
        await self.put(SALES["rules"], "half \ud800", expect=400)
        for path in ("catalog.md", "index.json", "../app.py", "sales/../sales/team-rules.md", ""):
            await self.put(path, "x", expect=404)
            await self.call("GET", "/api/templates/file?path=" + path, expect=404)
        await self.call("GET", "/api/templates/sales/files?variant=medium", expect=400)
        self.freeze(True)
        await self.put(SALES["rules"], "x", expect=409)
        self.assertEqual(self.db.q("SELECT * FROM team_template_edits"), [])


class InstructionTests(TemplateCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.team = await self.make()
        self.lead = self.team["program_ids"][0]
        self.base = f"/api/programs/{self.lead}/instructions"

    async def state(self, name=IDENTITY):
        out = await self.call("GET", self.base)
        file = next(f for f in out["files"] if f["name"] == name)
        return file["state"], file["default_changed"]

    async def test_edit_reset_and_a_missing_file(self):
        out = await self.call("GET", self.base)
        self.assertEqual(out["template"], {"id": "sales", "name": "Sales", "variant": "small", "role": "sales-lead", "title": "Sales Lead",
                                           "team_id": self.team["id"]})
        self.assertEqual([f["name"] for f in out["files"]], [IDENTITY, "team-rules.md", "common-house-rules.small.md", "your-team.md"])
        await self.call("PUT", f"/api/programs/{self.lead}/brain/{IDENTITY}", {"content": "mine"})
        self.assertEqual(await self.state(), ("edited", False))
        found = await self.call("GET", f"{self.base}/{IDENTITY}")
        self.assertEqual((found["content"], found["state"]), ("mine", "edited"))
        reset = await self.call("POST", f"{self.base}/{IDENTITY}/reset", {})
        self.assertEqual((reset["content"], reset["state"]), (found["default"], "default"))
        await self.call("DELETE", f"/api/programs/{self.lead}/brain/team-rules.md")
        self.assertEqual(await self.state("team-rules.md"), ("missing", False))
        await self.call("POST", f"{self.base}/team-rules.md/reset", {})
        self.assertEqual(await self.state("team-rules.md"), ("default", False))
        self.assertEqual(next(f["mode"] for f in self.ctx.brain.list(self.lead) if f["name"] == "team-rules.md"), "always")
        self.assertEqual([a for a, _ in self.audit()], ["template.team_create"] + ["template.instructions_reset"] * 2)

    async def test_a_newer_default_waits_for_the_user(self):
        old = self.ctx.brain.read(self.lead, IDENTITY)
        self.newer_library(SALES["small"], "newer\n")
        self.assertEqual(await self.state(), ("default", True))
        self.assertEqual(self.ctx.brain.read(self.lead, IDENTITY), old)
        out = await self.call("POST", f"{self.base}/{IDENTITY}/reset", {})
        self.assertEqual((out["content"], out["state"], out["default_changed"]), ("newer\n", "default", False))

    async def test_the_team_file_follows_the_team(self):
        checker = next(p for p in await self.programs() if p["template"]["role"] == "checker")
        await self.call("PUT", f"/api/programs/{checker['id']}", {"name": "Eagle"})
        self.assertEqual(await self.state("your-team.md"), ("default", True))
        out = await self.call("POST", f"{self.base}/your-team.md/reset", {})
        self.assertIn("**Eagle**: Checker", out["content"])
        self.assertEqual(await self.state("your-team.md"), ("default", False))

    async def test_other_programs_and_files(self):
        other = await self.h.make_program("Scout")
        self.assertEqual(await self.call("GET", f"/api/programs/{other['id']}/instructions"), {"template": None, "files": []})
        await self.call("GET", f"/api/programs/{other['id']}/instructions/{IDENTITY}", expect=404)
        await self.call("GET", self.base + "/MEMORY.md", expect=404)
        await self.call("POST", self.base + "/MEMORY.md/reset", {}, expect=404)
        self.assertFalse(self.service.made(other["id"]) or self.service.is_lead(other["id"]))


class FitTests(TemplateCase):
    async def fit(self, template="sales", variant="large", **over):
        return await self.call("POST", f"/api/templates/{template}/fit", {"variant": variant, **over})

    async def test_levels_and_reasons(self):
        out = await self.fit()
        self.assertEqual((out["level"], {r["level"] for r in out["roles"]}, out["programs"]), ("none", {"none"}, {"needed": 5, "free": 64, "ok": True}))
        big = await self.h.make_provider(context_tokens=200000)
        out = await self.fit()
        self.assertEqual((out["level"], [r["reasons"] for r in out["roles"]]), ("good", [[]] * 5))
        self.assertTrue(all(10_000 < r["need_tokens"] < 60_000 for r in out["roles"]))
        small = await self.fit(variant="small")
        self.assertLess(small["roles"][0]["need_tokens"], out["roles"][0]["need_tokens"])
        tiny = await self.h.make_provider(name="Local", model="llama3.1:8b", context_tokens=8000, max_output_tokens=512)
        out = await self.fit(resources={"default": {"provider_id": big["id"]}, "roles": {"checker": {"provider_id": tiny["id"]}}})
        self.assertEqual(out["level"], "warn")
        self.assertIn("1 of 5 roles", out["summary"])
        checker = next(r for r in out["roles"] if r["id"] == "checker")
        self.assertEqual((checker["provider_name"], checker["model"], checker["context_tokens"]), ("Local", "llama3.1:8b", 8000))
        text = " ".join(checker["reasons"])
        for words in ("reads about 8,000 tokens at once", "small model (8b)", "at most 512 tokens"):
            self.assertIn(words, text)

    async def test_pictures_and_long_instructions(self):
        provider = await self.h.make_provider(context_tokens=200000)
        out = await self.fit("marketing")
        self.assertEqual([r["id"] for r in out["roles"] if "pictures" in " ".join(r["reasons"])], ["designer", "brand-claims-checker"])
        self.db.x("UPDATE providers SET vision=1 WHERE id=?", (provider["id"],))
        self.assertEqual((await self.fit("marketing"))["level"], "good")
        for path in ("marketing/designer.large.md", "marketing/team-rules.md"):
            await self.call("PUT", "/api/templates/file", {"path": path, "content": "x" * 39_000})
        designer = next(r for r in (await self.fit("marketing"))["roles"] if r["id"] == "designer")
        self.assertIn("Only 48,000 are loaded at once", " ".join(designer["reasons"]))

    async def test_the_optional_role(self):
        kind = team_library.load().teams["microsoft-infrastructure"]
        role = next(r["id"] for r in kind["roles"] if r["optional"])
        without, both = await self.fit(kind["id"]), await self.fit(kind["id"], optional=[role])
        self.assertEqual({r["id"] for r in both["roles"]} - {r["id"] for r in without["roles"]}, {role})
        self.assertEqual(both["programs"]["needed"], without["programs"]["needed"] + 1)

    def test_the_size_in_the_name(self):
        for name, size in (("llama3.1:8b", 8), ("qwen3-30b-a3b", 30), ("mixtral-8x7b", 56), ("Qwen2.5-1.5B-Instruct", 1.5),
                           ("gpt-oss:120b", 120), ("deepseek-chat", None), ("phi-3-mini-4k", None), ("", None)):
            self.assertEqual(team_templates.model_size(name), size, name)


class TrialTests(TemplateCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.llm = mock_llm.create_app(fake_key())
        self.server = TestServer(self.llm)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.provider = await self.h.make_provider(name="Mock", base_url=str(self.server.make_url("/v1")), model="mock-1", api_key=fake_key())

    @property
    def requests(self):
        return [r["body"] for r in self.llm[mock_llm.K_REQUESTS]]

    async def drive(self, request="Write to a made-up customer.", template="sales", expect=202, **over):
        out = await self.call("POST", f"/api/templates/{template}/trial", {"variant": "small", "request": request, **over}, expect=expect)
        return out["trial"] if expect == 202 else out

    async def ended(self):
        await until(lambda: self.service._trial_task.done())
        return (await self.call("GET", "/api/templates/trial"))["trial"]

    async def test_four_steps_and_nothing_is_made(self):
        self.assertEqual(await self.call("GET", "/api/templates/trial"), {"trial": None})
        await self.call("PUT", "/api/templates/file", {"path": SALES["small"], "content": "MY OWN LEAD"})
        sub = self.ctx.events.subscribe()
        before = {t: self.db.q(f"SELECT COUNT(*) AS n FROM {t}") for t in ("programs", "messages", "runs", "team_template_teams", "team_units")}
        trial = await self.drive()
        self.assertEqual((trial["state"], [s["state"] for s in trial["steps"]]), ("running", ["waiting"] * 4))
        trial = await self.ended()
        self.assertEqual((trial["state"], trial["detail"], [s["state"] for s in trial["steps"]]), ("done", "", ["done"] * 4))
        self.assertEqual([s["role"] for s in trial["steps"]], ["sales-lead", "outreach-writer", "checker", "sales-lead"])
        self.assertEqual({(s["provider_name"], s["model"]) for s in trial["steps"]}, {("Mock", "mock-1")})
        self.assertTrue(all("made-up customer" in s["text"] for s in trial["steps"]))         # the mock repeats the question
        self.assertEqual(before, {t: self.db.q(f"SELECT COUNT(*) AS n FROM {t}") for t in before})
        self.assertEqual(len(self.requests), 4)
        library = team_library.load()
        for body in self.requests:
            self.assertNotIn("tools", body)
            self.assertEqual(body["max_tokens"], 1500)
            system = body["messages"][0]["content"]
            self.assertIn(library.text("sales/team-rules.md"), system)
            self.assertIn(library.text("common/house-rules.small.md"), system)
            self.assertIn("This is a test drive", system)
        self.assertIn("MY OWN LEAD", self.requests[0]["messages"][0]["content"])
        self.assertIn("approval card", self.requests[3]["messages"][1]["content"])
        self.assertIn("From: Checker", self.requests[3]["messages"][1]["content"])
        self.assertEqual(self.audit()[-1][0], "template.trial")
        self.assertNotIn("made-up customer", json.dumps(self.audit()))
        kinds = set()
        while not sub.queue.empty():
            kinds.add(sub.queue.get_nowait().decode().split("\n")[0])
        self.assertIn("event: template.trial", kinds)

    async def test_the_lead_checks_in_the_small_executive_office(self):
        await self.drive(template="executive-office")
        trial = await self.ended()
        self.assertEqual([s["role"] for s in trial["steps"]], ["chief-of-staff", "scheduler", "chief-of-staff", "chief-of-staff"])

    async def test_stop(self):
        await self.drive("!slow 30\nHello")
        await until(lambda: self.requests)
        self.assertIn("already running", (await self.drive(expect=409))["error"])
        await self.call("POST", "/api/templates/trial/stop", {})
        trial = await self.ended()
        self.assertEqual((trial["state"], trial["detail"]), ("stopped", "You stopped the test drive."))
        self.assertEqual(len(self.requests), 1)
        await self.drive()
        self.assertEqual((await self.ended())["state"], "done")

    async def test_time_out(self):
        with mock.patch.object(team_templates, "TRIAL_STEP_SECONDS", 0.1):
            await self.drive("!slow 30\nHello")
            trial = await self.ended()
        self.assertEqual((trial["state"], [s["state"] for s in trial["steps"]]), ("failed", ["failed", "waiting", "waiting", "waiting"]))
        self.assertIn("took longer", trial["detail"])

    async def test_the_kill_switch_and_an_upgrade_end_it(self):
        await self.drive("!slow 30\nHello")
        await until(lambda: self.requests)
        await self.call("POST", "/api/kill", {"on": True})
        trial = await self.ended()
        self.assertEqual(trial["state"], "stopped")
        self.assertIn("kill switch", trial["detail"])
        self.assertIn("kill switch is on", (await self.drive(expect=409))["error"])
        await self.call("POST", "/api/kill", {"on": False})
        await self.drive("!slow 30\nHello")
        self.assertEqual(self.ctx.runtime.busy_programs(), [])          # an upgrade does not wait for it
        self.freeze(True)
        self.assertIn("upgrade", (await self.ended())["detail"])

    async def test_an_error_of_the_model(self):
        self.h.runtime.llm_backoff = 0.001
        await self.drive("!error 500 9\nHello")
        trial = await self.ended()
        self.assertEqual((trial["state"], trial["steps"][0]["state"]), ("failed", "failed"))
        self.assertIn("Sales Lead: ", trial["detail"])
        config = ProviderConfig.from_row({"name": "P", "api_key": fake_key(), "headers": json.dumps({"X-Other": fake_key()[::-1]})})
        text = self.service._explain(LLMError("no: %s %s" % (fake_key(), fake_key()[::-1])), config, None)
        self.assertEqual(text, "No: *** ***.")

    async def test_what_is_refused(self):
        await self.drive("", expect=400)
        await self.drive("x" * 4001, expect=400)
        self.db.x("DELETE FROM providers")
        self.assertIn("no LLM provider", (await self.drive(expect=409))["error"])
        self.assertEqual(await self.call("POST", "/api/templates/trial/stop", {}), {"trial": None})


if __name__ == "__main__":
    unittest.main()
