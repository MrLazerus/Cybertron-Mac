"""Audience of shared items ("Shared with"): a shared brain file or shared resource reaches only
the programs it is shared with, by every route. The real Runtime in the real control server
(fake gridctl/programd), a scripted LLM and scripts/mock_mcp.py as the MCP server.

Each test has a program inside the audience ("Scout") and one outside it ("Other"), and checks
both sides of every route: the prompt (ALWAYS text and the REFERENCE listing, resources),
brain_read / brain_search, the brain and resource listings of a program, the MCP tool list and
calls (also after a mid-run removal), secrets in env files, the MCP test routes, routines, the
brain review prompt, and what deleting a program does."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402
from test_mcp_runtime import MOCK, Case as RuntimeCase  # noqa: E402

from cybertron import audience  # noqa: E402
from cybertron.db import Database  # noqa: E402

SHARED = "/api/resources/shared"
ALWAYS_TEXT = "TEAM-ALWAYS-7f3a house rule"
REF_TEXT = "REFERENCE-9c1d deploy runbook"
VAULT_SECRET = "vault-secret-4242"


class Case(RuntimeCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.other = await self.make_program("Other")
        self.fake = self.ctx.gridctl.backend

    async def put(self, *resources, url=None, expect=200):
        return await self.call("PUT", url or self.url + "/resources", {"resources": list(resources)}, expect=expect)

    def system(self, index):
        return self.stub.requests[index]["messages"][0]["content"]

    async def results(self, program):
        return [(t["name"], t["status"], t["result"]) for t in await self.tools(program)]

    async def brain_names(self, program):
        return [(f["scope"], f["name"]) for f in (await self.call("GET", "/api/programs/%d/brain" % program["id"]))["files"]]


class BrainAudienceTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.call("PUT", "/api/brain/shared/Team.md", {"content": ALWAYS_TEXT, "mode": "always"}, expect=201)
        # created restricted in the same request: never shared with everyone first
        out = await self.call("PUT", "/api/brain/shared/Runbook.md",
                              {"content": "# Runbook\n" + REF_TEXT, "audience": [self.program["id"]]}, expect=201)
        self.assertEqual(out["audience"], [self.program["id"]])
        out = await self.call("PUT", "/api/brain/shared/Team.md/audience", {"audience": [self.program["id"]]})
        self.assertEqual((out["name"], out["audience"], out["content"]), ("Team.md", [self.program["id"]], ALWAYS_TEXT))

    async def test_listing_prompt_and_tools_follow_the_audience(self):
        listing = (await self.call("GET", "/api/brain/shared"))["files"]
        self.assertEqual({f["name"]: f["audience"] for f in listing},
                         {"Runbook.md": [self.program["id"]], "Team.md": [self.program["id"]]})
        # a program's Brain tab and always-on budget
        self.assertIn(("shared", "Team.md"), await self.brain_names(self.program))
        self.assertNotIn("Team.md", json.dumps(await self.brain_names(self.other)))
        self.assertNotIn("Runbook.md", json.dumps(await self.brain_names(self.other)))
        inside = (await self.call("GET", "/api/programs/%d/brain" % self.program["id"]))["always_chars"]
        outside = (await self.call("GET", "/api/programs/%d/brain" % self.other["id"]))["always_chars"]
        self.assertEqual(inside - outside, len(ALWAYS_TEXT))
        # the brain review prompt lists only what the program may read
        self.assertIn("Team.md", self.ctx.review.build_prompt(self.program))
        review = self.ctx.review.build_prompt(self.other)
        self.assertNotIn("Team.md", review)
        self.assertNotIn("Runbook.md", review)

        calls = [S.tool_call("brain_read", {"name": "Team.md"}, "c1"),
                 S.tool_call("brain_read", {"name": "Runbook"}, "c2"),
                 S.tool_call("brain_search", {"query": "REFERENCE-9c1d"}, "c3")]
        # outside: nothing in the prompt, nothing through the tools
        self.stub.script += [{"content": "", "tool_calls": calls}, {"content": "ok"}]
        await self.say("look", program=self.other)
        system = self.system(0)
        self.assertNotIn(ALWAYS_TEXT, system)
        self.assertNotIn("Team.md", system)
        self.assertNotIn("Runbook.md", system)
        read_team, read_ref, search = await self.results(self.other)
        self.assertEqual(read_team[1], "error")
        self.assertIn("No brain file named 'Team.md'", read_team[2])
        self.assertNotIn("Runbook", read_team[2])                   # the "Available:" list leaks nothing
        self.assertEqual(read_ref[1], "error")
        self.assertIn("No matches", search[2])
        everything = json.dumps(self.stub.requests)
        self.assertNotIn(ALWAYS_TEXT, everything)
        self.assertNotIn(REF_TEXT, everything)

        # inside: ALWAYS text in the prompt, the reference file listed and readable, searchable
        self.stub.script += [{"content": "", "tool_calls": calls}, {"content": "ok"}]
        await self.say("look")
        system = self.system(2)
        self.assertIn(ALWAYS_TEXT, system)
        self.assertIn('note="shared with selected programs"', system)
        self.assertIn("`Runbook.md`", system)
        read_team, read_ref, search = await self.results(self.program)
        self.assertEqual((read_team[1], read_ref[1], search[1]), ("ok", "ok", "ok"))
        self.assertIn(REF_TEXT, read_ref[2])
        self.assertIn("Runbook.md:2:", search[2])

    async def test_removal_mid_run_takes_effect_with_the_next_call(self):
        read = S.tool_call("brain_read", {"name": "Runbook.md"})

        def revoke(body):
            audience.put(self.ctx.db, audience.BRAIN, "Runbook.md", [self.other["id"]])
            return {"content": "", "tool_calls": [dict(read, id="c2")]}
        self.stub.script += [{"content": "", "tool_calls": [dict(read, id="c1")]}, revoke, {"content": "ok"}]
        await self.say("read twice")
        first, second = await self.results(self.program)
        self.assertEqual(first[1], "ok")
        self.assertIn(REF_TEXT, first[2])
        self.assertEqual(second[1], "error")
        self.assertNotIn(REF_TEXT, second[2])

    async def test_routines_get_the_same_rule(self):
        routine = (await self.call("POST", "/api/programs/%d/routines" % self.other["id"],
                                   {"name": "Daily", "schedule": "every 1d", "prompt": "read the runbook"},
                                   expect=201))["routine"]
        self.stub.script += [{"content": "", "tool_calls": [S.tool_call("brain_read", {"name": "Runbook.md"})]},
                             {"content": "ok"}]
        await self.call("POST", "/api/routines/%d/run" % routine["id"])
        await self.quiet(self.other)
        self.assertNotIn(ALWAYS_TEXT, self.system(0))
        (read,) = await self.results(self.other)
        self.assertEqual(read[1], "error")

    async def test_all_nobody_validation_audit_and_delete(self):
        bad = [{"audience": "all"}, {"audience": [True]}, {"audience": [0]}, {"audience": ["1"]},
               {"audience": [999]}, {}]
        for body in bad:
            await self.call("PUT", "/api/brain/shared/Team.md/audience", body, expect=400)
        await self.call("PUT", "/api/brain/shared/Nope.md/audience", {"audience": None}, expect=404)
        await self.call("PUT", "/api/brain/shared/Team.md", {"audience": [999]}, expect=400)
        # null = every program (the file behaves exactly as before the feature)
        out = await self.call("PUT", "/api/brain/shared/Team.md/audience", {"audience": None})
        self.assertIsNone(out["audience"])
        self.assertIn(("shared", "Team.md"), await self.brain_names(self.other))
        # [] = nobody
        await self.call("PUT", "/api/brain/shared/Team.md/audience", {"audience": []})
        self.assertNotIn(("shared", "Team.md"), await self.brain_names(self.program))
        self.assertNotIn(("shared", "Team.md"), await self.brain_names(self.other))
        entries = [json.loads(e["detail"]) for e in await self.audit() if e["action"] == "brain.audience"]
        self.assertEqual([e["to"] for e in entries][:3], [[], None, [self.program["id"]]])     # newest first
        # deleting a program takes it out of every audience
        await self.call("DELETE", "/api/programs/%d" % self.program["id"])
        self.assertEqual(audience.get(self.ctx.db, audience.BRAIN, "Runbook.md"), [])
        # a program created later does not inherit a restricted file (even if it got the old id)
        late = await self.make_program("Late")
        self.assertNotIn(("shared", "Runbook.md"), await self.brain_names(late))
        # deleting the file forgets its audience: a new file of that name is for everyone again
        await self.call("DELETE", "/api/brain/shared/Runbook.md")
        await self.call("PUT", "/api/brain/shared/Runbook.md", {"content": "x"}, expect=201)
        self.assertIsNone(audience.get(self.ctx.db, audience.BRAIN, "Runbook.md"))


class ResourceAudienceTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        mine = [self.program["id"]]
        out = await self.put(dict(self.res("Team Tools"), audience=mine),
                             {"name": "Vault", "kind": "api", "location": "https://vault", "notes": "VAULTNOTE",
                              "env": {"VAULT_TOKEN": VAULT_SECRET}, "audience": mine},
                             {"name": "Wiki", "kind": "url", "location": "https://wiki"}, url=SHARED)
        self.team, self.vault, self.wiki = out["resources"]
        self.assertEqual([r["audience"] for r in out["resources"]], [mine, mine, None])

    async def test_listing_env_prompt_tools_and_test_routes(self):
        # env files: the secret reaches the program inside only
        self.assertIn(VAULT_SECRET, self.fake.programs["scout"]["env"])
        self.assertNotIn(VAULT_SECRET, self.fake.programs["other"]["env"])
        # a program's Resources tab
        inside = await self.call("GET", "/api/programs/%d/resources" % self.program["id"])
        outside = await self.call("GET", "/api/programs/%d/resources" % self.other["id"])
        self.assertEqual([r["name"] for r in inside["shared"]], ["Team Tools", "Vault", "Wiki"])
        self.assertEqual([r["name"] for r in outside["shared"]], ["Wiki"])
        # test routes: as a program outside the audience, refused (and nothing contacted)
        await self.call("POST", "/api/programs/%d/resources/%d/mcp/test" % (self.other["id"], self.team["id"]), expect=404)
        await self.call("POST", "%s/%d/mcp/test?program=%d" % (SHARED, self.team["id"], self.other["id"]), expect=403)
        self.assertEqual(self.srv.seen_headers, [])
        ok = await self.call("POST", "%s/%d/mcp/test?program=%d" % (SHARED, self.team["id"], self.program["id"]))
        self.assertTrue(ok["ok"])

        echo = S.tool_call("mcp__team_tools__echo", {"text": "hi"})
        # outside: no tools, no mention, an attempted call is an unknown tool
        self.stub.script += [{"content": "", "tool_calls": [echo]}, {"content": "ok"}]
        await self.say("use it", program=self.other)
        self.assertFalse([n for n in self.offered(0) if n.startswith("mcp__")])
        system = self.system(0)
        for text in ("Team Tools", "Vault", "VAULTNOTE", "VAULT_TOKEN"):
            self.assertNotIn(text, system)
        self.assertIn("Wiki", system)
        (call,) = await self.results(self.other)
        self.assertEqual(call[1], "error")
        self.assertIn("Unknown tool", call[2])
        seen = len(self.srv.seen_headers)
        # inside: offered, listed, callable
        self.stub.script += [{"content": "", "tool_calls": [echo]}, {"content": "ok"}]
        await self.say("use it")
        self.assertIn("mcp__team_tools__echo", self.offered(2))
        system = self.system(2)
        self.assertIn("**Team Tools** (MCP server, shared with selected programs)", system)
        self.assertIn("`$VAULT_TOKEN`", system)
        self.assertIn("**Wiki** (url, shared with every program)", system)
        (call,) = await self.results(self.program)
        self.assertEqual((call[1], call[2]), ("ok", "hi"))
        self.assertGreater(len(self.srv.seen_headers), seen)

    async def test_removal_mid_run_takes_effect_with_the_next_call(self):
        echo = S.tool_call("mcp__team_tools__echo", {"text": "hi"})

        def revoke(body):
            audience.put(self.ctx.db, audience.RESOURCE, self.team["id"], [])
            return {"content": "", "tool_calls": [dict(echo, id="c2")]}
        self.stub.script += [{"content": "", "tool_calls": [dict(echo, id="c1")]}, revoke, {"content": "ok"}]
        await self.say("call twice")
        first, second = await self.results(self.program)
        self.assertEqual(first[1:], ("ok", "hi"))
        self.assertEqual(second[1], "error")
        self.assertIn("no longer configured for this program", second[2])

    async def test_audience_route_env_sessions_grants_and_delete(self):
        rid = self.team["id"]
        # an ALWAYS ALLOW grant and an open session of the program inside
        await self.call("PUT", "/api/programs/%d" % self.program["id"], {"allowed_tools": ["mcp__team_tools__echo"]})
        await self.call("POST", "%s/%d/mcp/test?program=%d" % (SHARED, rid, self.program["id"]))
        await self.ctx.mcp.toolset(self.ctx.db.one("SELECT * FROM programs WHERE id=?", (self.program["id"],)))
        # validation
        for body in ({"audience": "all"}, {"audience": [999]}, {"audience": [False]}, {}):
            await self.call("PUT", "%s/%d/audience" % (SHARED, rid), body, expect=400)
        await self.call("PUT", "%s/%d/audience" % (SHARED, 9999), {"audience": None}, expect=404)
        await self.put({"name": "x", "kind": "note", "audience": [999]}, url=SHARED, expect=400)
        # swap the audience: Vault's secret moves from one env file to the other at once
        out = await self.call("PUT", "%s/%d/audience" % (SHARED, self.vault["id"]), {"audience": [self.other["id"]]})
        self.assertEqual(next(r for r in out["resources"] if r["id"] == self.vault["id"])["audience"],
                         [self.other["id"]])
        self.assertNotIn(VAULT_SECRET, self.fake.programs["scout"]["env"])
        self.assertIn(VAULT_SECRET, self.fake.programs["other"]["env"])
        await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": [self.other["id"]]})
        # the program that lost the server: sessions ended, grant dropped (audited)
        self.assertFalse([k for k in self.ctx.mcp._sessions if k == (self.program["id"], rid)])
        program = await self.call("GET", "/api/programs/%d" % self.program["id"])
        self.assertNotIn("mcp__team_tools__echo", program["program"]["allowed_tools"])
        actions = [e["action"] for e in await self.audit()]
        self.assertIn("approval.grants_removed", actions)
        entry = json.loads(next(e["detail"] for e in await self.audit() if e["action"] == "resources.shared_audience"))
        self.assertEqual(entry["to"], [self.other["id"]])
        # null = every program again
        await self.call("PUT", "%s/%d/audience" % (SHARED, self.vault["id"]), {"audience": None})
        self.assertIn(VAULT_SECRET, self.fake.programs["scout"]["env"])
        # a list PUT without "audience" keeps the stored one; one that leaves a resource out
        # forgets it
        items = [{"id": r["id"], "name": r["name"], "kind": r["kind"], "location": r["location"],
                  **({"mcp": {**self.res("Team Tools")["mcp"], "headers": {"Authorization": ""}}} if r["kind"] == "mcp" else {})}
                 for r in (self.team, self.vault)]
        out = await self.put(*items, url=SHARED)
        self.assertEqual([r["audience"] for r in out["resources"]], [[self.other["id"]], None])
        await self.put(items[1], url=SHARED)
        self.assertIsNone(audience.get(self.ctx.db, audience.RESOURCE, rid))
        # deleting a program takes it out of every list
        await self.call("PUT", "%s/%d/audience" % (SHARED, self.vault["id"]), {"audience": [self.other["id"]]})
        await self.call("DELETE", "/api/programs/%d" % self.other["id"])
        self.assertEqual(audience.get(self.ctx.db, audience.RESOURCE, self.vault["id"]), [])
        late = await self.make_program("Late")
        self.assertNotIn(VAULT_SECRET, self.fake.programs["late"]["env"])
        self.assertEqual((await self.call("GET", "/api/programs/%d/resources" % late["id"]))["shared"], [])

    async def test_routines_and_programs_created_later(self):
        late = await self.make_program("Late")
        self.assertNotIn(VAULT_SECRET, self.fake.programs["late"]["env"])          # "All programs" items only
        routine = (await self.call("POST", "/api/programs/%d/routines" % late["id"],
                                   {"name": "Daily", "schedule": "every 1d", "prompt": "use the tools"},
                                   expect=201))["routine"]
        self.stub.script += [{"content": "ok"}]
        await self.call("POST", "/api/routines/%d/run" % routine["id"])
        await self.quiet(late)
        self.assertFalse([n for n in self.offered(0) if n.startswith("mcp__")])
        self.assertNotIn("Vault", self.system(0))
        self.assertIn("Wiki", self.system(0))


class RevocationReviewTests(Case):
    """Review findings: a revocation must not depend on this process's memory."""

    async def test_failed_env_write_is_retried_after_a_restart(self):
        from cybertron import api_resources
        from cybertron.db import PersistedIdSet

        out = await self.put({"name": "Vault", "kind": "api", "location": "https://vault",
                              "env": {"VAULT_TOKEN": VAULT_SECRET}}, url=SHARED)
        rid = out["resources"][0]["id"]
        self.assertIn(VAULT_SECRET, self.fake.programs["other"]["env"])
        self.assertIsInstance(self.ctx.env_dirty, PersistedIdSet)
        # Other loses Vault, but its env file cannot be written
        self.fake.fail["program-env"] = "busy"
        out = await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": [self.program["id"]]})
        self.assertTrue(out.get("warnings"))
        self.assertIn(VAULT_SECRET, self.fake.programs["other"]["env"])
        del self.fake.fail["program-env"]
        # "restart": the mark comes back from the database, not from memory
        self.ctx.env_dirty = self.ctx.db.id_set("env_dirty")
        self.assertIn(self.other["id"], self.ctx.env_dirty)
        self.assertEqual(await api_resources.retry_dirty_env(self.ctx), 0)
        self.assertNotIn(VAULT_SECRET, self.fake.programs["other"]["env"])
        self.assertIsNone(self.ctx.db.get_setting("env_dirty"))
        self.assertIn(VAULT_SECRET, self.fake.programs["scout"]["env"])

    async def test_env_retry_runs_at_start_up(self):
        self.ctx.env_dirty.add(self.other["id"])
        self.fake.programs["other"]["env"] = "STALE=1\n"
        from cybertron import app as app_mod
        await app_mod._retry_env(self.ctx)
        self.assertNotIn("STALE", self.fake.programs["other"]["env"])
        self.assertNotIn(self.other["id"], self.ctx.env_dirty)

    async def _stdio_used_by_scout(self):
        out = await self.put({"name": "Local", "kind": "mcp", "env": {},
                              "mcp": {"transport": "stdio", "command": sys.executable,
                                      "args": [MOCK, "--stdio"]}}, url=SHARED)
        rid = out["resources"][0]["id"]
        ok = await self.call("POST", "%s/%d/mcp/test?program=%d" % (SHARED, rid, self.program["id"]))
        self.assertTrue(ok["ok"], ok)
        backend = self.ctx.programd.backend
        self.assertTrue([s for s in backend._mcp["scout"].status()["servers"] if s["alive"]])
        # an unclean restart of the control server: the process lives on, the session is unknown
        self.ctx.mcp._sessions.clear()
        return rid, backend

    async def _settle(self):
        while self.ctx.mcp._bg:
            await asyncio.gather(*list(self.ctx.mcp._bg), return_exceptions=True)

    async def test_revoke_stops_a_command_server_unknown_to_this_process(self):
        rid, backend = await self._stdio_used_by_scout()
        await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": [self.other["id"]]})
        await self._settle()
        self.assertIn(("scout", "stop", "r%d" % rid), backend.mcp_calls)
        self.assertFalse([s for s in backend._mcp["scout"].status()["servers"] if s["alive"]])
        self.assertNotIn(("other", "stop", "r%d" % rid), backend.mcp_calls)   # it did not lose it

    async def test_revoke_retries_a_failed_stop_and_audits_giving_up(self):
        from cybertron.programd_client import ProgramdError

        rid, backend = await self._stdio_used_by_scout()
        self.ctx.mcp.REVOKE_STOP_DELAYS = (0, 0, 0)
        real = self.ctx.programd.mcp_stop
        failures = {"left": 1}

        async def flaky(slug, sid=None):
            if failures["left"]:
                failures["left"] -= 1
                raise ProgramdError(502, "busy")
            return await real(slug, sid)
        self.ctx.programd.mcp_stop = flaky
        await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": [self.other["id"]]})
        await self._settle()
        self.assertFalse([s for s in backend._mcp["scout"].status()["servers"] if s["alive"]])
        # never succeeds: audited
        await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": None})
        failures["left"] = 99
        await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": []})
        await self._settle()
        self.assertIn("mcp.revoke_failed", [e["action"] for e in await self.audit()])

    async def test_audience_put_looks_up_the_resource_after_reading_the_body(self):
        from unittest import mock

        from cybertron import api_resources

        out = await self.put({"name": "Vault", "kind": "api", "location": "https://vault",
                              "env": {"VAULT_TOKEN": VAULT_SECRET}}, url=SHARED)
        rid = out["resources"][0]["id"]
        real = api_resources.read_json

        async def racing(request):
            body = await real(request)
            # another tab's shared save deletes the resource while this body is read
            self.ctx.db.x("DELETE FROM resources WHERE id=?", (rid,))
            return body
        with mock.patch.object(api_resources, "read_json", racing):
            await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": None}, expect=404)
        self.assertIsNone(self.ctx.db.one("SELECT * FROM shared_audience WHERE ref=?", (str(rid),)))


class StdioLimitTests(Case):
    async def test_limit_counts_only_servers_shared_with_the_program(self):
        stdio = [{"name": "S%d" % i, "kind": "mcp", "mcp": {"transport": "stdio", "command": "true"},
                  "audience": [self.program["id"]] if i < 5 else [self.other["id"]]} for i in range(10)]
        await self.put(*stdio, url=SHARED)                       # 5 each: fine
        rid = (await self.call("GET", SHARED))["resources"][0]["id"]
        # sharing a sixth with Other is fine, sharing all ten with Other is not
        await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": [self.other["id"]]})
        await self.call("PUT", "%s/%d/audience" % (SHARED, rid), {"audience": None})
        stdio[0]["audience"] = None
        stdio[1]["audience"] = None
        stdio[2]["audience"] = None
        await self.put(*[dict(s, audience=None) for s in stdio], url=SHARED, expect=400)


class MigrationTests(unittest.TestCase):
    def test_existing_items_stay_shared_with_every_program(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cybertron.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT);"
                "INSERT INTO programs(id, slug, name) VALUES(1, 'a', 'A');"
                "CREATE TABLE resources(id INTEGER PRIMARY KEY, program_id INTEGER, name TEXT, kind TEXT, location TEXT,"
                " notes TEXT, env TEXT);"
                "INSERT INTO resources(id, program_id, name, kind, env) VALUES(5, 0, 'S', 'api', '{\"A\": \"1\"}');")
            conn.commit()
            conn.close()
            db = Database(path)
            self.assertEqual(db.q("SELECT * FROM shared_audience"), [])
            self.assertTrue(audience.allows(db, audience.RESOURCE, 5, 1))
            self.assertTrue(audience.allows(db, audience.BRAIN, "Any.md", 1))
            # repair on start: ids of programs that are gone, rows of resources that are gone
            db.x("INSERT INTO shared_audience VALUES('resource', '5', '[1, 77]')")
            db.x("INSERT INTO shared_audience VALUES('resource', '6', '[1]')")
            db.x("INSERT INTO shared_audience VALUES('brain', 'X.md', 'garbage')")
            db.close()
            db = Database(path)
            self.assertEqual(audience.get(db, audience.RESOURCE, 5), [1])
            self.assertIsNone(audience.get(db, audience.RESOURCE, 6))
            self.assertEqual(audience.get(db, audience.BRAIN, "X.md"), [])        # unreadable: nobody
            Database(path).close()                                                 # idempotent
            db.close()


class UnitTests(unittest.TestCase):
    def test_clean_and_rules(self):
        db = Database(":memory:")
        db.x("INSERT INTO programs(id, slug, name) VALUES(1, 'a', 'A')")
        db.x("INSERT INTO programs(id, slug, name) VALUES(2, 'b', 'B')")
        self.assertIsNone(audience.clean(db, None))
        self.assertEqual(audience.clean(db, [2, 1, 2]), [1, 2])
        self.assertEqual(audience.clean(db, []), [])
        for bad in ("all", [1.0], [True], [-1], [3], {"a": 1}, list(range(1, 1002))):
            with self.assertRaises(audience.AudienceError):
                audience.clean(db, bad)
        audience.put(db, audience.RESOURCE, 9, [2])
        self.assertFalse(audience.allows(db, audience.RESOURCE, 9, 1))
        self.assertTrue(audience.allows(db, audience.RESOURCE, 9, 2))
        self.assertFalse(audience.allows(db, audience.RESOURCE, 9, None))
        rows = [{"id": 9, "program_id": 0}, {"id": 10, "program_id": 0}, {"id": 11, "program_id": 1}]
        self.assertEqual([r["id"] for r in audience.filter_resources(db, rows, 1)], [10, 11])
        audience.remove_program(db, 2)
        self.assertEqual(audience.get(db, audience.RESOURCE, 9), [])
        db.close()

    def test_store_and_tool_reads_check_the_audience_themselves(self):
        """Defence in depth: a shared file read by name (not through a listing) is refused too."""
        import asyncio

        from cybertron.brain import BrainNotFound, BrainStore
        from cybertron.tools_server import BrainAccess

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(":memory:")
            db.x("INSERT INTO programs(id, slug, name) VALUES(1, 'a', 'A')")
            db.x("INSERT INTO programs(id, slug, name) VALUES(2, 'b', 'B')")
            store = BrainStore(db, tmp)
            store.write_shared("Secret.md", "classified")
            store.set_audience("Secret.md", [1])
            self.assertEqual(store.read_shared_for(1, "Secret.md"), "classified")
            with self.assertRaises(BrainNotFound):
                store.read_shared_for(2, "Secret.md")
            self.assertEqual([f["name"] for f in store.list_all(2) if f["scope"] == "shared"], [])
            ctx = type("Ctx", (), {"brain": store})()
            access = BrainAccess(ctx)
            self.assertEqual(asyncio.run(access.read(1, "Secret.md", "shared")), "classified")
            self.assertIsNone(asyncio.run(access.read(2, "Secret.md", "shared")))
            with self.assertRaises(BrainNotFound):
                store.set_audience("Missing.md", None)
            db.close()


if __name__ == "__main__":
    unittest.main()
