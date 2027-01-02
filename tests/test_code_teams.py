"""The Code tab and ready-made teams (server/cybertron/code_teams.py): the coding roles of a Software Engineering team get
Heavy coding, once, and nothing the user decides is changed."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from test_team_templates import TemplateCase

from cybertron import code_store, code_teams, team_library, team_templates

ENGINEERING = "software-engineering"
SMALL = {"coder", "qa-tester", "code-reviewer"}
LARGE = SMALL | {"security-reviewer", "release-engineer"}


class CodeTeamTests(TemplateCase):
    def roles(self, team):
        return {row["role"]: row["program_id"] for row in self.service.members(team["id"])}

    def heavy(self, team):
        return {role for role, program in self.roles(team).items() if code_store.heavy(self.db, program)}

    async def older_team(self, **over):
        """A team from before there was a hook."""
        with mock.patch.object(team_templates, "CREATED_HOOKS", []):
            return await self.make(ENGINEERING, **over)

    async def test_the_coding_roles_are_set_up(self):
        for variant, want in (("small", SMALL), ("large", LARGE)):
            with self.subTest(variant):
                team = await self.make(ENGINEERING, variant)
                self.assertEqual(self.heavy(team), want)
                roles = self.roles(team)
                self.assertGreater(set(roles), want)
                self.assertEqual({c["program_id"] for c in team["coding"]}, {roles[r] for r in want})
                self.assertTrue(all(c["on"] for c in team["coding"]))
                for role, program in roles.items():
                    seen = await self.call("GET", f"/api/programs/{program}/code")
                    self.assertEqual((seen["heavy_coding"], seen["coding_role"]), (role in want, role in want), role)
                    self.assertEqual(seen["rules"], [])         # nothing else is set
        entries = self.audit("code.heavy")
        self.assertEqual(len(entries), len(SMALL) + len(LARGE))

    async def test_the_roles_are_those_of_the_library(self):
        for template, roles in code_teams.CODING_ROLES.items():
            team = team_library.load().teams[template]
            self.assertTrue(team["code_tab"])
            self.assertLessEqual(set(roles), {r["id"] for r in team["roles"]})

    async def test_other_teams_are_not_changed(self):
        team = await self.make("sales")
        self.assertEqual((team["coding"], self.db.q("SELECT * FROM code_settings")), ([], []))
        lone = (await self.call("POST", "/api/programs", {"name": "Coder", "role": "Coder"}, expect=201))["program"]
        seen = await self.call("GET", f"/api/programs/{lone['id']}/code")
        self.assertEqual((seen["heavy_coding"], seen["coding_role"]), (False, False))
        await code_teams.catch_up(self.ctx)
        self.assertEqual(self.db.q("SELECT * FROM code_settings"), [])

    async def test_an_older_team_is_set_up_at_the_next_start(self):
        team = await self.older_team()
        self.assertEqual(self.heavy(team), set())
        self.assertEqual({c["on"] for c in team["coding"]}, {False})
        roles = self.roles(team)
        await self.call("PUT", f"/api/programs/{roles['coder']}/code/settings", {"heavy_coding": True})
        await self.call("PUT", f"/api/programs/{roles['coder']}/code/settings", {"heavy_coding": False})
        await code_teams.catch_up(self.ctx)
        self.assertEqual(self.heavy(team), SMALL - {"coder"})   # the user had decided about that one
        for program in (roles["qa-tester"], roles["code-reviewer"]):
            await self.call("PUT", f"/api/programs/{program}/code/settings", {"heavy_coding": False})
        await code_teams.catch_up(self.ctx)
        self.assertEqual(self.heavy(team), set())

    async def test_the_start_of_the_server_does_it(self):
        team = await self.older_team()
        self.ctx.code.start()
        await self.ctx.code._teams
        self.assertEqual(self.heavy(team), SMALL)

    async def test_it_waits_for_an_upgrade(self):
        team = await self.older_team()
        with mock.patch.object(code_teams, "LOOK_SECONDS", 0.01):
            real = self.ctx.updates.frozen
            self.ctx.updates.frozen = lambda: True
            task = asyncio.create_task(code_teams.catch_up(self.ctx))
            await asyncio.sleep(0.05)
            self.assertEqual((task.done(), self.heavy(team)), (False, set()))
            self.ctx.updates.frozen = real
            await task
        self.assertEqual(self.heavy(team), SMALL)

    async def test_a_program_that_was_deleted_is_left_out(self):
        team = await self.older_team()
        roles = self.roles(team)
        self.db.x("DELETE FROM programs WHERE id=?", (roles["coder"],))
        await code_teams.catch_up(self.ctx)
        self.assertFalse(code_store.decided(self.db, roles["coder"]))
        self.assertEqual(self.heavy(team), SMALL - {"coder"})

    async def test_a_hook_that_breaks_does_not_harm_the_team(self):
        with mock.patch.object(code_store, "set_setting", side_effect=RuntimeError("full disk")), self.assertLogs("cybertron", "ERROR"):
            team = await self.make(ENGINEERING)
        self.assertEqual(self.heavy(team), set())
        await code_teams.catch_up(self.ctx)                     # the next start makes up for it
        self.assertEqual(self.heavy(team), SMALL)


if __name__ == "__main__":
    unittest.main()
