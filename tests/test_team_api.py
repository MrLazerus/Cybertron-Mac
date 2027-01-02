"""Program teams over HTTP (server/cybertron/teams.py, api_teams.py): the organisation, previews,
confirmations, the switch that cannot be turned on yet, and programs that come and go. The rules of
the policy itself: test_team_policy.py. An older version on the same database: test_team_compat.py."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mcp_runtime as real  # noqa: E402 - the real runtime, for "always allow"
import test_runtime_support as S  # noqa: E402
from test_foundation_support import H, Harness  # noqa: E402

from cybertron import programs, teams  # noqa: E402
from cybertron.api_util import ApiError, runtime_call  # noqa: E402
from cybertron.db import Database  # noqa: E402
from cybertron.team_policy import Policy  # noqa: E402

TABLES = ("team_programs", "team_units", "team_members", "team_rules", "team_reach")
DOWN, UP = ["note", "question", "task"], ["note", "question"]


def program(ref):
    return {"kind": "program", "id": ref}


def unit(ref):
    return {"kind": "unit", "id": ref}


def allow(source, target, kinds=("note",)):
    return {"op": "rule.add", "effect": "allow", "from": source, "to": target, "kinds": list(kinds)}


def deny(source, target, kinds=None):
    return {"op": "rule.add", "effect": "deny", "from": source, "to": target, **({"kinds": list(kinds)} if kinds else {})}


class TeamCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(self.h.close)
        self.db = self.h.ctx.db
        self.call = self.h.call
        self.provider = await self.h.make_provider()

    async def make(self, *names, **over):
        return [(await self.h.make_program(name, **over))["id"] for name in names]

    async def teams(self):
        return await self.call("GET", "/api/teams")

    async def revision(self):
        return (await self.teams())["revision"]

    async def change(self, *changes, expect=200, **over):
        body = {"revision": await self.revision(), "changes": list(changes), **over}
        return await self.call("POST", "/api/teams/changes", body, expect=expect)

    async def unit(self, name="Coding", **over):
        return (await self.change({"op": "unit.add", "name": name, **over}))["created"]["unit_ids"][0]

    async def links(self):
        return {(link["from"], link["to"]): link["kinds"] for link in (await self.call("GET", "/api/teams/links"))["links"]}

    async def reasons(self, sender, receiver):
        out = await self.call("GET", f"/api/teams/links?from={sender}&to={receiver}")
        return {a["kind"]: a["reason"] for a in out["answers"]}

    async def confirm(self, *pairs, expect=200):
        waiting = {tuple(c["program_ids"]): c["fingerprint"] for c in (await self.teams())["confirmations"]["open"]}
        return await self.call("POST", "/api/teams/reach", {
            "pairs": [{"program_ids": list(p), "fingerprint": waiting[tuple(sorted(p))]} for p in pairs]}, expect=expect)

    def refused(self, answer, code):
        """An error with a code, and nothing else in it."""
        self.assertEqual(set(answer), {"error", "code"})
        self.assertEqual(answer["code"], code)
        self.assertTrue(answer["error"])

    def plain(self, answer):
        """An error in the form every route has always had."""
        self.assertEqual(set(answer), {"error"})
        self.assertTrue(answer["error"])

    def stored(self):
        out = {table: self.db.q(f"SELECT * FROM {table} ORDER BY 1, 2") for table in TABLES}
        out["settings"] = self.db.q("SELECT * FROM settings WHERE key LIKE 'team_%' ORDER BY key")
        return out

    async def audit(self, prefix="team."):
        entries = (await self.call("GET", "/api/audit?limit=500"))["entries"]
        return [{**e, "detail": json.loads(e["detail"])} for e in reversed(entries) if e["action"].startswith(prefix)]

    def listen(self):
        sub = self.h.ctx.events.subscribe()

        def read(kind="teams.updated"):
            out = []
            while not sub.queue.empty():
                head, body = sub.queue.get_nowait().decode("utf-8").strip().split("\n", 1)
                if kind is None or head == "event: " + kind:
                    out.append((head[7:], json.loads(body[6:])))
            return out if kind is None else [data for _, data in out]
        return read


class OrganisationTests(TeamCase):
    async def test_nothing_set_up(self):
        a, b = await self.make("Nova", "Iris")
        out = await self.teams()
        self.assertEqual({k: v for k, v in out.items() if k != "limits"}, {
            "revision": 0, "enabled": False, "available": True, "problem": None, "needs_you": 0, "units": [], "rules": [],
            "confirmations": {"open": [], "given": []}, "paused_unit_ids": [], "held": [], "exposure": [], "unclear": [],
            "escalations": [], "activity": {"runs_last_hour": 0, "runs_last_day": 0, "model_calls_last_day": 0, "reached": []},
            "usage": {"units": 0, "max_units": 64, "max_levels": 5, "rules": 0, "max_rules": 500}})
        self.assertEqual(out["limits"]["hops"], {"value": 8, "default": 8, "min": 1, "max": 20})
        self.assertEqual(await self.links(), {})
        self.assertEqual(set((await self.reasons(a, b)).values()), {"not_allowed"})

    async def test_build_change_and_take_apart(self):
        nova, iris, atlas, scout = await self.make("Nova", "Iris", "Atlas", "Scout")
        coding = await self.unit("Coding", purpose="Writes the code", manager_id=nova, member_ids=[iris, atlas])
        tests = await self.unit("Tests", parent_id=coding, manager_id=scout, template="none")
        out = await self.teams()
        self.assertEqual(out["units"], [
            {"id": coding, "parent_id": None, "name": "Coding", "purpose": "Writes the code", "manager_id": nova,
             "template": "managers_peers", "position": 1, "member_ids": [iris, atlas], "report_ids": [iris, atlas, scout]},
            {"id": tests, "parent_id": coding, "name": "Tests", "purpose": "", "manager_id": scout,
             "template": "none", "position": 1, "member_ids": [], "report_ids": []}])
        self.assertEqual(await self.links(), {
            (nova, iris): DOWN, (nova, atlas): DOWN, (nova, scout): DOWN, (iris, nova): UP, (atlas, nova): UP,
            (scout, nova): UP, (iris, atlas): UP, (atlas, iris): UP})

        # Atlas moves: what the old unit allowed ends with it.
        moved = await self.change({"op": "member.remove", "unit_id": coding, "program_id": atlas},
                                  {"op": "member.add", "unit_id": tests, "program_id": atlas},
                                  {"op": "unit.update", "id": tests, "template": "managers", "name": "Test lab"})
        self.assertEqual(moved["links"]["gained"], [{"from": atlas, "to": scout, "kinds": UP}, {"from": scout, "to": atlas, "kinds": DOWN}])
        self.assertEqual({(x["from"], x["to"]) for x in moved["links"]["lost"]},
                         {(nova, atlas), (atlas, nova), (iris, atlas), (atlas, iris)})
        self.assertNotIn((iris, atlas), await self.links())

        self.refused(await self.change({"op": "unit.delete", "id": coding}, expect=409), "unit_not_empty")
        await self.change({"op": "unit.delete", "id": tests}, {"op": "unit.delete", "id": coding})
        out = await self.teams()
        self.assertEqual((out["units"], out["problem"], self.stored()["team_members"]), ([], None, []))
        self.assertEqual(await self.links(), {})
        self.assertEqual(len((await self.call("GET", "/api/programs"))["programs"]), 4)      # no program is touched

    async def test_starter_units(self):
        out = await self.change({"op": "unit.add", "name": "marketing"}, {"op": "unit.starter"})
        self.assertEqual(len(out["created"]["unit_ids"]), 7)
        self.assertEqual([u["name"] for u in (await self.teams())["units"]],
                         ["marketing", "R&D", "Accounting", "Coding", "Sales", "Support", "Feature requests"])
        again = await self.change({"op": "unit.starter"})
        self.assertEqual((again["changed"], again["created"]["unit_ids"]), (False, []))

    async def test_rules(self):
        nova, iris, atlas = await self.make("Nova", "Iris", "Atlas")
        sales = await self.unit("Sales", manager_id=iris, member_ids=[atlas], template="none")
        out = await self.change(allow(program(nova), unit(sales), ["task", "note"]), deny(program(nova), program(atlas), ["task"]))
        first, second = out["created"]["rule_ids"]
        self.assertEqual(await self.links(), {(nova, iris): ["note", "task"], (nova, atlas): ["note"]})
        rules = (await self.teams())["rules"]
        self.assertEqual([(r["id"], r["effect"], r["from"], r["to"], r["kinds"], r["all_kinds"], r["readable"]) for r in rules], [
            (first, "allow", program(nova), unit(sales), ["note", "task"], False, True),
            (second, "deny", program(nova), program(atlas), ["task"], False, True)])
        answers = (await self.call("GET", f"/api/teams/links?from={nova}&to={atlas}"))["answers"]
        self.assertEqual([(a["kind"], a["ok"], a["reason"], a["rule_id"]) for a in answers], [
            ("note", True, "allowed", first), ("question", False, "not_allowed", None), ("task", False, "denied", second),
            ("reply", False, "not_allowed", None)])
        # The same rule again changes nothing.
        revision = await self.revision()
        again = await self.change(allow(program(nova), unit(sales), ["note", "task"]))
        self.assertEqual((again["changed"], again["revision"], again["created"]["rule_ids"]), (False, revision, []))
        # Another kind between the same two is another rule.
        third = (await self.change(allow(program(nova), unit(sales), ["question"])))["created"]["rule_ids"][0]
        self.assertEqual((await self.links())[(nova, atlas)], ["note", "question"])
        # Deleting the unit takes its rules along; ids are not used twice.
        await self.change({"op": "rule.delete", "id": third})
        await self.change({"op": "unit.delete", "id": sales})
        self.assertEqual([r["id"] for r in (await self.teams())["rules"]], [second])
        await self.change({"op": "rule.delete", "id": second})
        out = await self.change(allow(program(nova), program(iris)))
        self.assertEqual(out["created"]["rule_ids"], [third + 1])
        # The log says the same about a rule that goes as about one that comes.
        log = [e["detail"] for e in await self.audit() if e["detail"].get("id") in (second, third)]
        for rule_id, kinds, target in ((second, ["task"], {"program": "atlas", "id": atlas}), (third, ["question"], {"unit": "Sales", "id": sales})):
            added, deleted = [{k: v for k, v in d.items() if k != "op"} for d in log if d["op"].startswith("rule.") and d["id"] == rule_id]
            self.assertEqual(added, deleted)
            self.assertEqual((deleted["from"], deleted["to"], deleted["kinds"]), ({"program": "nova", "id": nova}, target, kinds))

    async def test_a_cut_closes_both_directions_for_every_kind(self):
        nova, iris, atlas = await self.make("Nova", "Iris", "Atlas")
        coding = await self.unit("Coding", member_ids=[nova, iris, atlas])
        out = await self.change({"op": "cut", "from": program(nova), "to": program(iris)})
        self.assertEqual({(x["from"], x["to"]) for x in out["links"]["lost"]}, {(nova, iris), (iris, nova)})
        for pair in ((nova, iris), (iris, nova)):
            self.assertEqual(set((await self.reasons(*pair)).values()), {"denied"})
        rules = (await self.teams())["rules"]
        self.assertEqual([(r["effect"], r["all_kinds"], r["kinds"]) for r in rules],
                         [("deny", True, ["note", "question", "task", "reply"])] * 2)
        again = await self.change({"op": "cut", "from": program(iris), "to": program(nova)})
        self.assertFalse(again["changed"])
        sales = await self.unit("Sales", member_ids=[atlas])
        await self.change(allow(program(nova), unit(sales)))
        await self.change({"op": "cut", "from": unit(coding), "to": unit(sales)})
        self.assertEqual(await self.links(), {})

    async def test_all_or_nothing(self):
        nova, = await self.make("Nova")
        before, revision = self.stored(), await self.revision()
        out = await self.change({"op": "unit.add", "name": "One"}, {"op": "unit.starter"},
                                allow(program(nova), program(999)), expect=404)
        self.plain(out)
        self.assertEqual((self.stored(), await self.revision(), await self.audit()), (before, revision, []))

    async def test_a_preview_shows_what_saving_does_and_saves_nothing(self):
        nova, iris, atlas = await self.make("Nova", "Iris", "Atlas")
        vault, = await self.make("Vault", allow_internet=False)
        coding = await self.unit("Coding", manager_id=nova, member_ids=[iris])
        events = self.listen()
        for changes in (
                [{"op": "member.add", "unit_id": coding, "program_id": atlas}],
                [{"op": "member.add", "unit_id": coding, "program_id": vault}, {"op": "unit.starter"}],
                [{"op": "unit.update", "id": coding, "manager_id": atlas}, {"op": "member.remove", "unit_id": coding, "program_id": atlas}],
                [deny(program(iris), unit(coding), ["question"]), allow(program(vault), program(nova), ["task"])],
                [{"op": "cut", "from": program(atlas), "to": program(iris)}],
                [{"op": "unit.update", "id": coding, "template": "none"}]):
            before, log = self.stored(), len(await self.audit())
            shown = await self.change(*changes, dry_run=True)
            self.assertEqual((self.stored(), len(await self.audit()), events()), (before, log, []))
            self.assertEqual((shown["dry_run"], shown["created"]), (True, {"unit_ids": [], "rule_ids": []}))
            self.assertEqual(shown["revision"], await self.revision())
            links, was = await self.links(), shown["links"]
            saved = await self.change(*changes)
            self.assertEqual(saved["revision"], shown["revision"] + 1)
            for key in ("changed", "links", "waiting", "problem", "enabled"):
                self.assertEqual(shown[key], saved[key], (key, changes))
            # ... and it is what really opened and closed.
            now = await self.links()
            self.assertEqual({(x["from"], x["to"]) for x in was["gained"]},
                             {k for k in now if set(now[k]) - set(links.get(k, []))})
            self.assertEqual({(x["from"], x["to"]) for x in was["lost"]},
                             {k for k in links if set(links[k]) - set(now.get(k, []))})
            self.assertEqual(len(events()), 1)

    async def test_revision(self):
        nova, iris = await self.make("Nova", "Iris")
        old = await self.revision()
        await self.unit("Coding")
        self.assertEqual(await self.revision(), old + 1)
        add = {"op": "unit.add", "name": "Sales"}
        cut = {"op": "cut", "from": program(nova), "to": program(iris)}
        for body in ({"changes": [add]}, {"revision": "1", "changes": [add]}, {"revision": True, "changes": [add]}):
            self.plain(await self.call("POST", "/api/teams/changes", body, expect=400))
        for dry_run in (True, False):
            self.refused(await self.change(add, revision=old, dry_run=dry_run, expect=409), "stale_revision")
            # A cut together with something else is not only a cut.
            self.refused(await self.change(cut, add, revision=old, dry_run=dry_run, expect=409), "stale_revision")
        self.assertEqual(len((await self.teams())["rules"]), 0)
        # A cut alone always works.
        out = await self.call("POST", "/api/teams/changes", {"revision": old, "changes": [cut]})
        self.assertEqual((out["changed"], out["revision"]), (True, old + 2))
        await self.call("POST", "/api/teams/changes", {"changes": [cut], "dry_run": True})

    async def test_structure_is_checked_once_all_changes_are_made(self):
        nova, iris, atlas = await self.make("Nova", "Iris", "Atlas")
        a = await self.unit("A")
        b = await self.unit("B", parent_id=a)
        c = await self.unit("C", parent_id=b)
        before = self.stored()
        for parent, child in ((c, a), (a, a), (b, a)):
            self.refused(await self.change({"op": "unit.update", "id": child, "parent_id": parent}, expect=409), "unit_loop")
        self.refused(await self.change({"op": "unit.update", "id": a, "manager_id": nova},
                                       {"op": "unit.update", "id": b, "manager_id": iris},
                                       {"op": "member.add", "unit_id": b, "program_id": nova}, expect=409), "manager_loop")
        self.refused(await self.change({"op": "unit.update", "id": a, "manager_id": nova},
                                       {"op": "unit.update", "id": c, "manager_id": iris},
                                       {"op": "unit.add", "name": "D", "manager_id": atlas, "member_ids": [nova]},
                                       {"op": "member.add", "unit_id": a, "program_id": iris},
                                       {"op": "member.add", "unit_id": c, "program_id": atlas}, expect=409), "manager_loop")
        self.assertEqual(self.stored(), before)
        # Turned upside down in one step: a loop only on the way there.
        await self.change({"op": "unit.update", "id": a, "parent_id": b}, {"op": "unit.update", "id": b, "parent_id": None})
        self.assertEqual({u["id"]: u["parent_id"] for u in (await self.teams())["units"]}, {a: b, b: None, c: b})
        # One member more, or another manager, is enough for a circle.
        await self.change({"op": "unit.update", "id": a, "manager_id": nova}, {"op": "member.add", "unit_id": a, "program_id": iris},
                          {"op": "unit.update", "id": c, "manager_id": iris}, {"op": "member.add", "unit_id": b, "program_id": nova})
        before = self.stored()
        for change in ({"op": "member.add", "unit_id": c, "program_id": nova}, {"op": "unit.update", "id": b, "manager_id": iris}):
            answer = await self.change(change, expect=409)
            self.refused(answer, "manager_loop")
            self.assertIn("Iris", answer["error"])
        self.assertEqual(self.stored(), before)

    async def test_limits_of_the_organisation(self):
        nova, iris = await self.make("Nova", "Iris")
        parent = None
        for level in range(5):
            parent = await self.unit("L%d" % level, **({"parent_id": parent} if parent else {}))
        self.refused(await self.change({"op": "unit.add", "name": "L6", "parent_id": parent}, expect=409), "limit_reached")
        await self.change(*[{"op": "unit.add", "name": "U%d" % n} for n in range(59)])
        self.refused(await self.change({"op": "unit.add", "name": "One more"}, expect=409), "limit_reached")
        self.assertEqual((await self.teams())["usage"]["units"], 64)

        with self.db.tx():
            for n in range(500):
                self.db.x("INSERT INTO team_rules(effect, from_kind, from_id, to_kind, to_id, kinds, created_at) "
                          "VALUES(?, 'unit', ?, 'unit', ?, '[\"note\"]', 'x')", (("allow", "deny")[n % 2], 1 + n % 64, 1 + n // 64))
        self.refused(await self.change(allow(program(nova), program(iris)), expect=409), "limit_reached")
        self.refused(await self.change(deny(program(nova), program(iris), ["note"]), expect=409), "limit_reached")
        # A cut must always be possible, and it does not use up the limit.
        await self.change({"op": "cut", "from": program(nova), "to": program(iris)})
        usage = (await self.teams())["usage"]
        self.assertEqual((usage["rules"], usage["max_rules"]), (500, 500))

        self.plain(await self.change(*[{"op": "unit.starter"}] * 201, expect=400))

    async def test_wrong_requests_get_a_plain_error(self):
        nova, iris = await self.make("Nova", "Iris")
        coding = await self.unit("Coding")
        for change in (
                "cut", {}, {"op": "program.delete"}, {"op": ["cut"]}, {"op": "unit.add"}, {"op": "unit.add", "name": "  "},
                {"op": "unit.add", "name": "x" * 61}, {"op": "unit.add", "name": "X", "purpose": "x" * 401},
                {"op": "unit.add", "name": "X", "template": "everything"}, {"op": "unit.add", "name": "X", "template": ["none"]},
                {"op": "unit.add", "name": "X", "member_ids": "1"}, {"op": "unit.add", "name": "X", "member_ids": [True]},
                {"op": "unit.add", "name": "X", "member_ids": [nova] * 65}, {"op": "unit.add", "name": "X", "member_ids": [2**63]},
                {"op": "unit.add", "name": "\u200b\u202e"}, {"op": "unit.add", "name": "\u200d"}, {"op": "unit.add", "name": "\ud800"},
                {"op": "unit.update", "id": 2**70, "name": "X"}, {"op": "unit.update", "id": coding, "position": float("inf")},
                {"op": "cut", "from": program(2**63), "to": program(nova)}, {"op": "confirmation.revoke", "program_ids": [nova, 2**63]},
                {"op": "\ud800"},
                {"op": "unit.add", "name": "X", "parent_id": "1"}, {"op": "unit.update", "id": coding},
                {"op": "unit.update", "id": coding, "position": -1}, {"op": "unit.update", "name": "X"},
                {"op": "member.add", "unit_id": coding}, {"op": "member.add", "unit_id": coding, "program_id": 1.5},
                allow(program(nova), program(nova)), allow(program(nova), program(iris), []),
                allow(program(nova), program(iris), ["reply"]), allow(program(nova), program(iris), ["shout"]),
                allow(program(nova), "iris"), allow(program(nova), {"kind": "everybody", "id": 1}), allow(program(nova), {"kind": "unit"}),
                {"op": "rule.add", "effect": "allow", "from": program(nova), "to": program(iris)},
                {"op": "rule.add", "effect": "maybe", "from": program(nova), "to": program(iris), "kinds": ["note"]},
                {"op": "rule.delete"}, {"op": "cut", "from": program(nova), "to": program(nova)}, {"op": "cut", "from": program(nova)},
                {"op": "confirmation.revoke", "program_ids": [nova]}, {"op": "confirmation.revoke", "program_ids": [nova, nova]}):
            self.plain(await self.change(change, expect=400))
        for change in (
                {"op": "unit.update", "id": 99, "name": "X"}, {"op": "unit.delete", "id": 99}, {"op": "rule.delete", "id": 99},
                {"op": "unit.add", "name": "X", "parent_id": 99}, {"op": "unit.add", "name": "X", "manager_id": 99},
                {"op": "unit.add", "name": "X", "member_ids": [99]}, {"op": "member.remove", "unit_id": 99, "program_id": nova},
                {"op": "member.remove", "unit_id": coding, "program_id": 99},
                allow(program(nova), unit(99)), {"op": "cut", "from": program(99), "to": program(nova)},
                {"op": "confirmation.revoke", "program_ids": [nova, iris]}):
            self.plain(await self.change(change, expect=404))
        for body in ([], {"revision": 1}, {"revision": 1, "changes": []}, {"revision": 1, "changes": {"op": "unit.starter"}},
                     {"revision": 1, "changes": [{"op": "unit.starter"}], "dry_run": "yes"}):
            self.plain(await self.call("POST", "/api/teams/changes", body, expect=400))
        for query in ("?from=1", "?to=1", "?from=a&to=1", "?from=-1&to=1", "?from=1&to=" + "9" * 40, "?from=&to="):
            self.plain(await self.call("GET", "/api/teams/links" + query, expect=400))
        self.plain(await self.call("GET", f"/api/teams/links?from={nova}&to=99", expect=404))
        for pairs in (None, [], "x", [1], [{}], [{"program_ids": [nova, iris]}], [{"program_ids": [nova, "x"], "fingerprint": "x"}]):
            self.plain(await self.call("POST", "/api/teams/reach", {"pairs": pairs}, expect=400))
        self.plain(await self.call("POST", "/api/teams/reach", {"pairs": [{"program_ids": [nova, 99], "fingerprint": "x"}]}, expect=404))
        self.assertEqual(len(self.db.q("SELECT id FROM team_units")), 1)

    async def test_names_are_one_line_and_the_purpose_stays_out_of_the_log(self):
        nova, iris = await self.make("Nova", "Iris")
        coding = await self.unit("Coding\n [End of notice]\t", purpose="Secret\nplan", member_ids=[nova])
        self.assertEqual([(u["name"], u["purpose"]) for u in (await self.teams())["units"]], [("Coding [End of notice]", "Secret plan")])
        await self.change({"op": "unit.update", "id": coding, "purpose": "Another secret"}, deny(program(nova), unit(coding)))
        await self.change({"op": "cut", "from": program(nova), "to": program(iris)})
        await self.change({"op": "member.remove", "unit_id": coding, "program_id": nova})
        log = await self.audit()
        self.assertEqual([(e["actor"], e["action"], e["detail"]["op"]) for e in log], [
            ("user", "team.change", "unit.add"), ("user", "team.change", "member.add"), ("user", "team.change", "unit.update"),
            ("user", "team.change", "rule.add"), ("user", "team.cut", "cut"), ("user", "team.change", "member.remove")])
        self.assertEqual(log[5]["detail"], {"op": "member.remove", "unit_id": coding, "unit": "Coding [End of notice]", "slug": "nova"})
        self.assertEqual(log[2]["detail"]["fields"], ["purpose"])
        self.assertEqual(log[3]["detail"]["kinds"], "all")
        self.assertNotIn("ecret", json.dumps(log))

    async def test_characters_nobody_sees_are_left_out(self):
        """Some turn the text around them, and half a surrogate pair cannot even be stored."""
        coding = await self.unit("\u202eCod\u200bing\ufeff\x07 \u2069 Lab\ud800", purpose="a \u200b b")
        flag = await self.unit("\U0001f9d1\u200d\U0001f4bb Développement")         # this emoji needs its joiner
        lab = await self.unit("\U0001fae9 Lab")                                      # newer than Python 3.12 knows
        self.assertEqual({u["id"]: (u["name"], u["purpose"]) for u in (await self.teams())["units"]},
                         {coding: ("Coding Lab", "a b"), flag: ("\U0001f9d1\u200d\U0001f4bb Développement", ""), lab: ("\U0001fae9 Lab", "")})


class DamagedTests(TeamCase):
    """One row that cannot be read stops everything, says so, and can be removed."""
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.nova, self.iris = await self.make("Nova", "Iris")
        self.coding = await self.unit("Coding", member_ids=[self.nova, self.iris])
        self.assertEqual(len(await self.links()), 2)

    async def broken(self, text):
        out = await self.teams()
        self.assertIn(text, out["problem"])
        self.assertEqual((out["needs_you"], (await self.call("GET", "/api/state"))["teams"]["needs_you"]), (1, 1))
        links = await self.call("GET", "/api/teams/links")
        self.assertEqual((links["links"], links["problem"]), ([], out["problem"]))
        self.assertEqual(set((await self.reasons(self.nova, self.iris)).values()), {"unreadable"})
        return out

    async def whole(self):
        out = await self.teams()
        self.assertEqual((out["problem"], out["needs_you"], len(await self.links())), (None, 0, 2))

    def rule(self, effect="allow", source=("program", 1), target=("program", 2), kinds='["note"]'):
        return self.db.x("INSERT INTO team_rules(effect, from_kind, from_id, to_kind, to_id, kinds, created_at) "
                         "VALUES(?,?,?,?,?,?,'2027-01-01T00:00:00Z')", (effect, *source, *target, kinds))

    async def test_rules(self):
        for values in ({"effect": "maybe"}, {"kinds": '["note","shout"]'}, {"kinds": "[]"}, {"kinds": "note"}, {"kinds": "*"},
                       {"kinds": None}, {"kinds": '{"note":1}'}, {"kinds": '["reply"]'}, {"kinds": '[["note"]]'}, {"source": ("program", 99)},
                       {"target": ("unit", 99)}, {"target": ("everybody", 1)}, {"effect": "deny", "kinds": '["shout"]'}):
            rule_id = self.rule(**values)
            out = await self.broken("Rule %d cannot be read." % rule_id)
            shown = next(r for r in out["rules"] if r["id"] == rule_id)
            self.assertEqual((shown["readable"], shown["kinds"]), (False, []), values)
            # Changes still work, and say that nothing is open.
            self.assertIn("cannot be read", (await self.change({"op": "unit.update", "id": self.coding, "purpose": str(values)}))["problem"])
            await self.change({"op": "rule.delete", "id": rule_id})
            await self.whole()

    async def test_units_members_and_limits(self):
        self.db.x("UPDATE team_units SET template='council'")
        await self.broken('The unit "Coding" cannot be read.')
        await self.change({"op": "unit.update", "id": self.coding, "template": "managers_peers"})
        await self.whole()
        for column in ("parent_id", "manager_id"):
            self.db.x(f"UPDATE team_units SET {column}=99")
            await self.broken('The unit "Coding" cannot be read.')
            await self.change({"op": "unit.update", "id": self.coding, column: None})
            await self.whole()
        self.db.x("UPDATE team_units SET parent_id=id")
        await self.broken("Some units are part of each other.")
        await self.change({"op": "unit.update", "id": self.coding, "parent_id": None})
        await self.whole()
        for unit_id, program_id in ((77, self.nova), (self.coding, 99), (77, 99)):
            self.db.x("INSERT INTO team_members(unit_id, program_id) VALUES(?,?)", (unit_id, program_id))
            await self.broken("A member of a unit cannot be read (unit %d, program %d)." % (unit_id, program_id))
            await self.change({"op": "member.remove", "unit_id": unit_id, "program_id": program_id})
            await self.whole()
        other = await self.unit("Other", manager_id=self.nova, member_ids=[self.iris])
        self.db.x("UPDATE team_units SET manager_id=? WHERE id=?", (self.iris, self.coding))
        await self.broken("Some programs manage each other.")
        await self.change({"op": "unit.delete", "id": other}, {"op": "unit.update", "id": self.coding, "manager_id": None})
        await self.whole()
        for column in ("parent_id", "manager_id"):                            # not even a number
            self.db.x(f"UPDATE team_units SET {column}='zz'")
            await self.broken('The unit "Coding" cannot be read.')
            await self.change({"op": "unit.update", "id": self.coding, column: None})
            await self.whole()
        for raw in ("{", "[1]", '{"hops":99}', '{"hops":"8"}', '{"hops":true}'):
            self.db.set_setting("team_limits", raw)
            await self.broken("The limits cannot be read.")
            await self.call("PUT", "/api/teams/settings", {"revision": await self.revision(), "limits": {"hops": 8}})
            await self.whole()
        self.db.set_setting("team_limits", '{"from_a_newer_version":5}')       # a name nobody here uses stops nothing
        await self.whole()

    async def test_a_cut_works_on_a_damaged_organisation(self):
        self.rule(effect="maybe")
        out = await self.change({"op": "cut", "from": program(self.nova), "to": program(self.iris)})
        self.assertTrue(out["changed"])

    async def test_a_member_of_nothing_counts_also_without_any_unit(self):
        await self.change({"op": "unit.delete", "id": self.coding})
        self.db.x("INSERT INTO team_members(unit_id, program_id) VALUES(?,?)", (self.coding, self.nova))
        await self.broken("A member of a unit cannot be read")

    async def test_limits_that_cannot_be_read_count_also_without_any_unit(self):
        await self.change({"op": "unit.delete", "id": self.coding})
        self.db.set_setting("team_limits", "{")
        await self.broken("The limits cannot be read.")

    async def test_bytes_that_are_no_text(self):
        """A damaged text is shown with a mark in it. SQLite's own error would stop every answer with the
        row, and it quotes the whole value: here the secret header of an MCP server."""
        self.db.x("UPDATE team_units SET name=CAST(? AS TEXT)", (b"Cod\xffing",))
        self.db.x("INSERT INTO resources(program_id, name, kind, env, mcp) VALUES(?, 'Files', 'mcp', '{}', CAST(? AS TEXT))", (
            self.nova, b'{"transport":"http","url":"http://127.0.0.1:9/\xff","headers":{"Authorization":"Bearer hush"}}'))
        with self.assertNoLogs(level="ERROR"):
            self.assertEqual([u["name"] for u in (await self.teams())["units"]], ["Cod\ufffding"])
            self.assertEqual((await self.reasons(self.nova, self.iris))["note"], "confirm")      # the server counts
            await self.call("GET", "/api/state")
            shown = (await self.call("GET", f"/api/programs/{self.nova}/resources"))["resources"]
        self.assertEqual([r["name"] for r in shown], ["Files"])
        self.assertNotIn("hush", json.dumps(shown))

    async def test_the_state_is_there_whatever_happens_to_the_teams(self):
        with mock.patch.object(teams, "load", side_effect=RuntimeError("x")), self.assertLogs("cybertron.teams", "ERROR"):
            state = await self.call("GET", "/api/state")
        self.assertEqual((state["teams"], len(state["programs"])), ({"enabled": False, "needs_you": 1}, 2))

    async def test_a_confirmation_that_cannot_be_read_is_none(self):
        vault, = await self.make("Vault", allow_internet=False)
        await self.change({"op": "member.add", "unit_id": self.coding, "program_id": vault})
        before = await self.teams()
        for low, high in ((None, vault), (self.nova, None), (vault, self.nova), ("x", vault), (None, None)):
            self.db.x("INSERT INTO team_reach VALUES(?,?,'f','2027-01-01T00:00:00Z')", (low, high))
        self.assertEqual(await self.teams(), before)
        self.assertEqual((len(before["confirmations"]["open"]), before["confirmations"]["given"], len(await self.links())), (2, [], 2))
        self.assertEqual((await self.call("GET", "/api/state"))["teams"]["needs_you"], 0)

    async def test_what_waits_because_of_the_user_is_not_counted_after_a_repair(self):
        vault, = await self.make("Vault", allow_internet=False)
        self.db.set_setting("team_limits", "{")
        out = await self.change({"op": "member.add", "unit_id": self.coding, "program_id": vault})
        self.assertEqual([w["lapsed"] for w in out["waiting"]], [False, False])
        await self.broken("The limits cannot be read.")                 # which checks that needs_you is 1: this problem
        await self.call("PUT", "/api/teams/settings", {"revision": await self.revision(), "limits": {"hops": 8}})
        await self.whole()


class ReachTests(TeamCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.nova, self.iris = await self.make("Nova", "Iris")
        self.pair = [self.nova, self.iris]
        self.coding = await self.unit("Coding", member_ids=self.pair)

    async def put(self, program_id, **body):
        return await self.call("PUT", f"/api/programs/{program_id}", body)

    async def given(self):
        return [(c["program_ids"], c["valid"]) for c in (await self.teams())["confirmations"]["given"]]

    async def open(self):
        return [(c["program_ids"], c["lapsed"]) for c in (await self.teams())["confirmations"]["open"]]

    async def needs_you(self):
        return (await self.call("GET", "/api/state"))["teams"]["needs_you"]

    async def test_a_link_across_a_difference_waits_for_the_user(self):
        vault, = await self.make("Vault", allow_internet=False)
        out = await self.change({"op": "member.add", "unit_id": self.coding, "program_id": vault})
        self.assertEqual(out["links"], {"gained": [], "lost": []})
        self.assertEqual([(w["type"], w["program_ids"], w["names"], w["differs"], w["lapsed"]) for w in out["waiting"]], [
            ("reach", [self.nova, vault], ["Nova", "Vault"], [{"what": "internet", "values": [True, False]}], False),
            ("reach", [self.iris, vault], ["Iris", "Vault"], [{"what": "internet", "values": [True, False]}], False)])
        self.assertEqual((await self.teams())["confirmations"]["open"], out["waiting"])
        self.assertEqual(await self.needs_you(), 0)             # the user has just seen it
        self.assertEqual(await self.reasons(self.nova, vault),
                         {"note": "confirm", "question": "confirm", "task": "not_allowed", "reply": "confirm"})
        revision = await self.revision()
        done = await self.confirm([vault, self.nova])
        self.assertEqual(done, {"revision": revision, "confirmed": [[self.nova, vault]], "links": {"gained": [
            {"from": self.nova, "to": vault, "kinds": UP}, {"from": vault, "to": self.nova, "kinds": UP}]}})
        self.assertEqual((await self.open(), await self.given()), ([([self.iris, vault], False)], [([self.nova, vault], True)]))
        entry = (await self.audit("team.reach"))[-1]
        self.assertEqual(entry["detail"], {"program_ids": [self.nova, vault], "slugs": ["nova", "vault"], "differs": ["internet"]})
        # Again, from a second tab: nothing to do, no error.
        shown = out["waiting"][0]["fingerprint"]
        again = await self.call("POST", "/api/teams/reach", {"pairs": [{"program_ids": [self.nova, vault], "fingerprint": shown}]})
        self.assertEqual(again["confirmed"], [])
        # Taken back.
        out = await self.change({"op": "confirmation.revoke", "program_ids": [vault, self.nova]})
        self.assertEqual(len(out["links"]["lost"]), 2)
        self.assertEqual((await self.given(), len(await self.open()), await self.needs_you()), ([], 2, 0))

    async def test_only_what_was_shown_can_be_confirmed_and_all_or_none(self):
        vault, safe = await self.make("Vault", "Safe", allow_internet=False)
        out = await self.change(*[{"op": "member.add", "unit_id": self.coding, "program_id": p} for p in (vault, safe)])
        shown = [{"program_ids": w["program_ids"], "fingerprint": w["fingerprint"]} for w in out["waiting"]]
        self.assertEqual(len(shown), 4)
        await self.put(safe, allow_sudo=True)
        answer = await self.call("POST", "/api/teams/reach", {"pairs": shown}, expect=409)
        self.refused(answer, "reach_changed")
        self.assertIn("Nova and Safe", answer["error"])
        self.assertEqual(await self.given(), [])
        # A pair that is not linked any more.
        await self.change({"op": "cut", "from": program(self.nova), "to": program(vault)})
        self.refused(await self.call("POST", "/api/teams/reach", {"pairs": shown[:1]}, expect=409), "reach_changed")

    async def test_a_confirmation_that_ended_is_not_taken_for_done(self):
        """Confirmed, then another reach, then cut: confirming what is shown now confirms nothing."""
        vault, = await self.make("Vault", allow_internet=False)
        await self.change({"op": "member.add", "unit_id": self.coding, "program_id": vault})
        await self.confirm([self.nova, vault])
        await self.put(vault, allow_sudo=True)
        shown = (await self.teams())["confirmations"]["open"][0]
        self.assertEqual(shown["program_ids"], [self.nova, vault])
        await self.change({"op": "cut", "from": program(self.nova), "to": program(vault)})
        self.refused(await self.call("POST", "/api/teams/reach", {
            "pairs": [{"program_ids": [self.nova, vault], "fingerprint": shown["fingerprint"]}]}, expect=409), "reach_changed")

    async def test_the_same_pair_twice_is_confirmed_once(self):
        vault, = await self.make("Vault", allow_internet=False)
        out = await self.change({"op": "member.add", "unit_id": self.coding, "program_id": vault})
        one, two = [{"program_ids": w["program_ids"], "fingerprint": w["fingerprint"]} for w in out["waiting"]]
        events = self.listen()
        out = await self.call("POST", "/api/teams/reach", {"pairs": [two, one, {**one, "program_ids": one["program_ids"][::-1]}, two]})
        self.assertEqual(out["confirmed"], [two["program_ids"], one["program_ids"]])
        self.assertEqual((len(await self.audit("team.reach")), len(events())), (2, 1))
        # ... but each with what was shown for it.
        self.refused(await self.call("POST", "/api/teams/reach", {"pairs": [one, {**one, "fingerprint": "x"}]}, expect=409), "reach_changed")

    async def test_a_confirmation_ends_with_every_change_of_reach(self):
        """Each thing of design "Reach", changed the way the user changes it."""
        other = await self.h.make_provider(name="Local", base_url="http://127.0.0.1:11434/v1", api_key="", model="m")
        spare = await self.h.make_provider(name="Spare", base_url="https://spare.example/v1", model="m")
        vault, = await self.make("Vault", allow_internet=False)
        await self.change({"op": "member.remove", "unit_id": self.coding, "program_id": self.iris},
                          {"op": "member.add", "unit_id": self.coding, "program_id": vault})
        pair = [self.nova, vault]
        server = {"name": "Files", "kind": "mcp", "mcp": {"transport": "http", "url": "http://127.0.0.1:9/mcp"}}
        command = {"name": "Local", "kind": "mcp", "mcp": {"transport": "stdio", "command": "true"}}
        nova = f"/api/programs/{self.nova}"

        async def shared_only_with(*ids):
            rid = self.db.one("SELECT id FROM resources WHERE program_id IS NULL OR program_id=0")["id"]
            await self.call("PUT", f"/api/resources/shared/{rid}/audience", {"audience": list(ids)})

        steps = [
            ("sudo", lambda: self.put(self.nova, allow_sudo=True)),
            ("local network", lambda: self.put(self.nova, local_network=["192.168.1.20:8080"])),
            ("approval mode", lambda: self.put(self.nova, approval_mode="ask")),
            ("always allow", lambda: self.put(self.nova, allowed_tools=["file_read", "shell_exec"])),
            ("own provider", lambda: self.put(vault, provider_id=other["id"])),
            ("address of a provider", lambda: self.call("PUT", f"/api/providers/{other['id']}", {"base_url": "http://127.0.0.1:1234/v1"})),
            ("protocol of a provider", lambda: self.call("PUT", f"/api/providers/{other['id']}", {"protocol": "anthropic"})),
            ("default provider created", lambda: self.h.make_provider(name="New", base_url="https://new.example/v1", is_default=True)),
            ("default provider", lambda: self.call("PUT", f"/api/providers/{spare['id']}", {"is_default": True})),
            ("default provider deleted", lambda: self.call("DELETE", f"/api/providers/{spare['id']}")),
            ("MCP server", lambda: self.call("PUT", nova + "/resources", {"resources": [server]})),
            ("MCP server switched off", lambda: self.call("PUT", nova + "/resources", {
                "resources": [{**server, "mcp": {**server["mcp"], "enabled": False}}]})),
            ("shared MCP server", lambda: self.call("PUT", "/api/resources/shared", {
                "resources": [{**server, "mcp": {**server["mcp"], "url": "http://127.0.0.1:9/shared"}}]})),
            ("shared with fewer", lambda: shared_only_with(vault)),
            # A program that can do less must not steer one that can do more, whatever the "more" is.
            ("command MCP server", lambda: self.call("PUT", nova + "/resources", {"resources": [command]})),
            ("credentials", lambda: self.call("PUT", nova + "/resources", {"resources": [
                {"name": "Shop", "kind": "api", "location": "https://shop.example", "env": {"SHOP_KEY": "12345678"}}]})),
        ]
        events = self.listen()
        for what, change in steps:
            await self.confirm(pair)
            self.assertEqual((await self.given(), await self.open(), await self.needs_you(), len(await self.links())),
                             ([(pair, True)], [], 0, 2), what)
            events()
            revision = await self.revision()
            await change()
            self.assertEqual((await self.given(), await self.open(), await self.needs_you(), await self.links()),
                             ([(pair, False)], [(pair, True)], 1, {}), what)
            self.assertEqual(events()[-1], {"revision": revision, "enabled": False, "needs_you": 1}, what)
        await self.confirm(pair)
        # These change nothing that counts.
        events()
        await self.put(self.nova, name="Nova Prime", role="Lead", max_steps=7, color="green", model="other")
        await self.put(self.nova, allowed_tools=["shell_exec", "file_write"])
        await self.call("POST", nova + "/messages", {"text": "hello"})
        self.assertEqual((await self.given(), await self.needs_you(), events()), ([(pair, True)], 0, []))

    async def test_a_link_between_equals_closes_when_one_changes(self):
        events = self.listen()
        self.assertEqual(len(await self.links()), 2)
        await self.put(self.iris, allow_internet=False)
        self.assertEqual((await self.links(), await self.open(), await self.needs_you()), ({}, [(self.pair, True)], 1))
        self.assertEqual([e["needs_you"] for e in events()], [1])
        # Back as it was: open again without a question.
        await self.put(self.iris, allow_internet=True)
        self.assertEqual((len(await self.links()), await self.open(), await self.needs_you()), (2, [], 0))
        self.assertEqual([e["needs_you"] for e in events()], [0])

    async def test_a_link_that_opened_by_itself_and_closes_is_reported(self):
        """Asked for, never confirmed, then equal (so open), then different again: the user must hear of it."""
        vault, = await self.make("Vault", allow_internet=False)
        await self.change({"op": "member.add", "unit_id": self.coding, "program_id": vault},
                          {"op": "member.remove", "unit_id": self.coding, "program_id": self.iris})
        self.assertEqual((await self.open(), await self.needs_you()), ([([self.nova, vault], False)], 0))
        await self.put(vault, allow_internet=True)
        self.assertEqual(len(await self.links()), 2)
        await self.put(vault, allow_internet=False)
        self.assertEqual((await self.open(), await self.needs_you()), ([([self.nova, vault], True)], 1))

    async def vault(self):
        """Nova and Vault wait for the user, who has just been told so."""
        vault, = await self.make("Vault", allow_internet=False)
        await self.change({"op": "member.add", "unit_id": self.coding, "program_id": vault},
                          {"op": "member.remove", "unit_id": self.coding, "program_id": self.iris})
        return vault

    async def test_open_pages_hear_of_everything_they_show(self):
        """Also when the number of things to look at stays the same."""
        vault, events = await self.vault(), self.listen()
        await self.put(vault, allow_sudo=True)                              # still waits, for something else now
        self.assertEqual([e["needs_you"] for e in events()], [0])
        await self.put(vault, allow_sudo=False, allow_internet=True)        # open without a question
        self.assertEqual([e["needs_you"] for e in events()], [0])
        # A confirmation that no longer counts, of a pair that is not linked.
        await self.put(vault, allow_internet=False)
        await self.confirm([self.nova, vault])
        await self.change({"op": "cut", "from": program(self.nova), "to": program(vault)})
        events()
        await self.put(vault, allow_sudo=True)
        self.assertEqual((len(events()), await self.given()), (1, [([self.nova, vault], False)]))

    async def test_the_first_change_after_a_start_is_reported(self):
        self.h.ctx.teams = teams.TeamService(self.h.ctx)
        events = self.listen()
        await self.put(self.iris, allow_internet=False)
        self.assertEqual([e["needs_you"] for e in events()], [1])

    async def test_rules_count_without_any_unit(self):
        await self.change({"op": "unit.delete", "id": self.coding}, allow(program(self.nova), program(self.iris)))
        events = self.listen()
        await self.put(self.iris, allow_internet=False)
        self.assertEqual(([e["needs_you"] for e in events()], await self.needs_you()), ([1], 1))

    async def test_asked_again_after_an_old_confirmation(self):
        """Confirmed, then another reach, then closed and opened by the user: a question from now, not a
        link that closed by itself."""
        vault = await self.vault()
        await self.confirm([self.nova, vault])
        await self.put(vault, allow_sudo=True)
        self.assertEqual((await self.open(), await self.needs_you()), ([([self.nova, vault], True)], 1))
        cut = (await self.change({"op": "cut", "from": program(self.nova), "to": program(vault)}))["created"]["rule_ids"]
        await self.change(*[{"op": "rule.delete", "id": rule_id} for rule_id in cut])
        self.assertEqual((await self.open(), await self.needs_you()), ([([self.nova, vault], False)], 0))

    async def test_what_was_asked_is_not_forgotten_while_something_cannot_be_read(self):
        vault, = await self.make("Vault", allow_internet=False)
        rule_id = (await self.change(allow(program(self.nova), program(vault))))["created"]["rule_ids"][0]
        self.db.x("UPDATE team_rules SET kinds='[\"shout\"]' WHERE id=?", (rule_id,))
        await self.put(self.iris, allowed_tools=["shell_exec"])             # anything that looks at the links
        self.db.x("UPDATE team_rules SET kinds='[\"note\"]' WHERE id=?", (rule_id,))         # a version that can read it
        self.assertEqual((await self.open(), await self.needs_you()), ([([self.nova, vault], False)], 0))

    async def test_a_confirmation_is_taken_back_once(self):
        vault = await self.vault()
        await self.confirm([self.nova, vault])
        revoke = {"op": "confirmation.revoke", "program_ids": [self.nova, vault]}
        await self.change(revoke)
        self.plain(await self.change(revoke, expect=404))

    async def test_a_second_fingerprint_for_the_same_pair_is_checked_too(self):
        await self.vault()
        shown = (await self.teams())["confirmations"]["open"][0]
        one = {"program_ids": shown["program_ids"], "fingerprint": shown["fingerprint"]}
        self.refused(await self.call("POST", "/api/teams/reach", {"pairs": [one, {**one, "fingerprint": "x"}]}, expect=409), "reach_changed")
        self.assertEqual(await self.given(), [])

    async def test_a_fault_here_does_not_stop_a_change_elsewhere(self):
        with mock.patch.object(teams, "load", side_effect=RuntimeError("x")), self.assertLogs("cybertron.teams", "ERROR"):
            self.assertTrue((await self.put(self.iris, allow_sudo=True))["program"]["allow_sudo"])

    async def test_half_a_change_of_a_program_counts(self):
        """The first step is stored and the second one fails: open pages must hear of the first."""
        fail = self.h.ctx.gridctl.backend.fail
        for command, body in (("program-internet", {"allow_sudo": True, "allow_internet": False}),
                              ("program-localnet", {"allow_sudo": False, "allow_internet": False, "local_network": ["192.168.1.20:8080"]})):
            await self.put(self.iris, allow_sudo=body["allow_sudo"] is False, allow_internet=True)
            await self.put(self.nova, allow_sudo=body["allow_sudo"] is False)
            self.assertEqual((len(await self.links()), await self.needs_you()), (2, 0))
            events = self.listen()
            fail[command] = "iptables busy"
            self.plain(await self.call("PUT", f"/api/programs/{self.iris}", body, expect=502))
            fail.clear()
            seen = events(None)
            self.assertEqual([d["program"]["allow_sudo"] for kind, d in seen if kind == "program.updated"], [body["allow_sudo"]])
            # The link that has closed, and Iris, of whom nobody knows what the failed command has done.
            self.assertEqual([d["needs_you"] for kind, d in seen if kind == "teams.updated"], [2])
            self.assertEqual((await self.teams())["unclear"], [{"program_id": self.iris, "what": "access"}])
            self.assertEqual((await self.links(), await self.open()), ({}, [(self.pair, True)]))
        # Asked for, then equal through a half change, then different again: reported.
        await self.put(self.nova, allow_sudo=False)
        vault, = await self.make("Vault", allow_internet=False)
        await self.change({"op": "unit.add", "name": "Lab", "member_ids": [self.nova, vault]},
                          {"op": "member.remove", "unit_id": self.coding, "program_id": self.iris})
        self.assertEqual((await self.open(), await self.needs_you()), ([([self.nova, vault], False)], 0))
        fail["program-localnet"] = "iptables busy"
        await self.call("PUT", f"/api/programs/{vault}", {"allow_internet": True, "local_network": ["192.168.1.20:8080"]}, expect=502)
        fail.clear()
        self.assertEqual(len(await self.links()), 2)
        await self.put(self.nova, allow_internet=False)
        self.assertEqual((await self.open(), await self.needs_you()), ([([self.nova, vault], True)], 2))
        await self.put(vault, local_network=[])         # the user sets it again, and it works
        self.assertEqual(((await self.teams())["unclear"], await self.needs_you()), ([], 1))

    async def test_which_provider_counts(self):
        """The one the runtime uses: its own, else the default, else the first."""
        def used(program_id):
            return teams.load(self.db).programs[program_id].reach.provider
        other = await self.h.make_provider(name="Other", base_url="https://other.example/v1")
        await self.put(self.iris, provider_id=other["id"])
        first = ("openai", "https://api.deepseek.com/v1")
        self.assertEqual((used(self.nova), used(self.iris)), (first, ("openai", "https://other.example/v1")))
        self.db.x("UPDATE providers SET is_default=(id=?)", (other["id"],))
        self.assertEqual(used(self.nova), used(self.iris))
        self.db.x("UPDATE providers SET is_default=0")
        self.assertEqual(used(self.nova), first)
        self.db.x("UPDATE providers SET protocol=NULL")                 # as the runtime reads it
        self.assertEqual(used(self.nova), first)
        self.db.x("DELETE FROM providers")
        self.assertEqual((used(self.nova), used(self.iris)), (("", ""), ("", "")))

    async def test_an_mcp_server_is_http_unless_it_is_a_command(self):
        def reach():
            return teams.load(self.db).programs[self.nova].reach.mcp
        for cfg, found in (('{"transport":"http","url":"http://a/"}', ("http://a/",)), ('{"url":"http://a/"}', ("http://a/",)),
                           ('{"transport":"HTTP","url":"http://a/"}', ("http://a/",)), ('{"transport":"stdio","url":"http://a/"}', ()),
                           ('{"url":"http://a/","enabled":false}', ())):
            self.db.x("DELETE FROM resources")
            self.db.x("INSERT INTO resources(program_id, name, kind, mcp) VALUES(?,'Files','mcp',?)", (self.nova, cfg))
            self.assertEqual(reach(), found, cfg)

    async def test_one_change_is_worked_out_once(self):
        """Each of these publishes every program, and with 64 of them one look at all links takes a while."""
        other = await self.h.make_provider(name="Other", base_url="https://other.example/v1")
        ids = [self.nova, self.iris, *await self.make("Atlas", "Scout", "Vault")]
        await self.call("PUT", "/api/resources/shared", {"resources": [
            {"name": "Files", "kind": "mcp", "mcp": {"transport": "http", "url": "http://127.0.0.1:9/mcp"}}]})
        for program_id in ids:
            await self.put(program_id, provider_id=other["id"], allowed_tools=["mcp__files__read"])

        async def start():
            self.h.ctx.teams = teams.TeamService(self.h.ctx)
            for program_id in ids:
                self.h.ctx.programs.publish(program_id)
        for what, change in (("start", start), ("provider deleted", lambda: self.call("DELETE", f"/api/providers/{other['id']}")),
                             ("shared server removed", lambda: self.call("PUT", "/api/resources/shared", {"resources": []}))):
            events = self.listen()
            with mock.patch.object(teams, "load", wraps=teams.load) as load:
                await change()
            self.assertLessEqual(load.call_count, 2, what)
            self.assertEqual([d["program"]["id"] for kind, d in events(None) if kind == "program.updated"], ids, what)
        self.assertEqual({p["id"]: (p["provider_id"], p["allowed_tools"]) for p in (await self.call("GET", "/api/programs"))["programs"]},
                         {program_id: (None, []) for program_id in ids})

    async def test_what_else_a_resource_gives_a_program(self):
        """The variables of every kind are in its environment, also those of an MCP server that is switched off.
        And an MCP server of which one may use more tools is a difference too."""
        url = f"/api/programs/{self.iris}/resources"
        server = {"name": "Pay", "kind": "mcp", "mcp": {"transport": "http", "url": "http://127.0.0.1:9/mcp", "disabled_tools": ["delete_all"]}}
        pay = (await self.call("PUT", url, {"resources": [{**server, "env": {"PAYROLL_KEY": "abcdefgh12345678"},
                                                           "mcp": {**server["mcp"], "enabled": False}}]}))["resources"][0]
        self.assertEqual(await self.links(), {})
        entry, = (await self.teams())["confirmations"]["open"]
        self.assertEqual(entry["differs"], [
            {"what": "credentials", "values": [[], [{"resource_id": pay["id"], "name": "Pay", "variables": ["PAYROLL_KEY"]}]]}])
        self.assertNotIn("abcdefgh12345678", json.dumps(await self.teams()))
        server["id"] = pay["id"]
        await self.call("PUT", url, {"resources": [server]})
        entry, = (await self.teams())["confirmations"]["open"]
        self.assertEqual([d for d in entry["differs"] if d["what"] == "mcp"], [{"what": "mcp", "values": [[], ["http://127.0.0.1:9/mcp without delete_all"]]}])
        await self.confirm(self.pair)
        self.assertEqual(len(await self.links()), 2)
        server["mcp"]["disabled_tools"] = []
        await self.call("PUT", url, {"resources": [server]})
        self.assertEqual(await self.links(), {})                # the user has confirmed it without that tool

    async def test_a_confirmed_provider_can_be_taken_back(self):
        """The two do not differ, so there was nothing but the new address to confirm."""
        provider = self.db.one("SELECT id FROM providers WHERE is_default=1")["id"]
        self.assertEqual(len(await self.links()), 2)
        await self.call("PUT", f"/api/providers/{provider}", {"base_url": "https://elsewhere.example/v1"})
        self.assertEqual(await self.links(), {})
        await self.confirm(self.pair)
        self.assertEqual((await self.given(), len(await self.links())), ([(self.pair, True)], 2))
        await self.change({"op": "confirmation.revoke", "program_ids": self.pair})
        self.assertEqual((await self.links(), await self.given(), len(await self.open())), ({}, [], 1))

    async def test_harmless_always_allow_does_not_count(self):
        await self.put(self.nova, approval_mode="ask")
        await self.put(self.iris, approval_mode="ask", allowed_tools=["file_read", "browser_snapshot", "team_send"])
        self.assertEqual(len(await self.links()), 2)
        await self.put(self.iris, allowed_tools=["mcp__files__write"])
        self.assertEqual((await self.open())[0], (self.pair, True))
        self.assertEqual((await self.teams())["confirmations"]["open"][0]["differs"], [{"what": "approval", "values": ["ask", "auto"]}])


class AlwaysAllowTests(real.Case):
    async def test_always_allow_in_an_approval_closes_the_link(self):
        """The user clicks it in the chat, not in the settings; the real runtime stores it."""
        nova = await self.make_program("Nova")
        ids = [self.program["id"], nova["id"]]
        for program_id in ids:
            await self.call("PUT", f"/api/programs/{program_id}", {"approval_mode": "ask"})
        await self.call("POST", "/api/teams/changes", {"revision": 0, "changes": [
            {"op": "unit.add", "name": "Coding", "member_ids": ids}]})
        self.assertEqual(len((await self.call("GET", "/api/teams/links"))["links"]), 2)
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "true"}, "c1")]}, {"content": "done"}]
        await self.say("go", wait=False)
        await S.wait_until(lambda: self.ctx.db.one("SELECT id FROM approvals WHERE status='pending'"))
        approval = self.ctx.db.one("SELECT id FROM approvals WHERE status='pending'")
        sub = self.ctx.events.subscribe()
        await self.call("POST", "/api/approvals/%d" % approval["id"], {"decision": "approve", "always": True})
        await self.quiet()
        self.assertEqual((await self.call("GET", "/api/teams/links"))["links"], [])
        self.assertEqual((await self.call("GET", "/api/state"))["teams"]["needs_you"], 1)
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        self.assertEqual(len([f for f in frames if f.startswith(b"event: teams.updated\n")]), 1)


class SwitchTests(TeamCase):
    async def settings(self, expect=200, **body):
        return await self.call("PUT", "/api/teams/settings", body, expect=expect)

    async def test_it_cannot_be_switched_on_without_the_page(self):
        switch = mock.patch.object(teams, "UI_AVAILABLE", False)
        switch.start()
        self.addCleanup(switch.stop)
        revision = await self.revision()
        for extra in ({}, {"revision": revision}, {"revision": revision, "dry_run": True}, {"revision": revision, "accept_open_routes": True},
                      {"revision": revision, "limits": {"hops": 3}}):
            self.refused(await self.settings(enabled=True, expect=409, **extra), "not_available")
        self.assertEqual((self.stored()["settings"], await self.audit()), ([], []))

    async def test_switching_on_shows_the_links_and_needs_the_open_routes_accepted(self):
        nova, iris = await self.make("Nova", "Iris")
        await self.unit("Coding", member_ids=[nova, iris])
        revision = await self.revision()
        self.assertFalse((await self.teams())["enabled"])           # off until the user says so
        self.plain(await self.settings(enabled=True, accept_open_routes=True, expect=400))      # the revision is missing
        self.refused(await self.settings(enabled=True, accept_open_routes=True, revision=revision + 1, expect=409), "stale_revision")
        shown = await self.settings(enabled=True, revision=revision, dry_run=True)
        self.assertEqual(shown["links"], (await self.call("GET", "/api/teams/links"))["links"])
        self.assertEqual({(link["from"], link["to"]) for link in shown["links"]}, {(nova, iris), (iris, nova)})
        self.assertEqual([r["id"] for r in shown["open_routes"]], ["ports", "shared_memory", "background_jobs"])
        self.assertTrue(all(r["title"] and r["text"] for r in shown["open_routes"]))
        self.refused(await self.settings(enabled=True, revision=revision, expect=409), "open_routes")
        self.refused(await self.settings(enabled=True, revision=revision, accept_open_routes=False, expect=409), "open_routes")
        self.plain(await self.settings(enabled=True, revision=revision, accept_open_routes="yes", expect=400))
        self.assertEqual((self.db.get_setting("team_enabled"), await self.revision(), await self.audit("team.settings")), (None, revision, []))
        out = await self.settings(enabled=True, revision=revision, accept_open_routes=True)
        self.assertEqual((out["enabled"], out["changed"], "links" in out, "open_routes" in out), (True, True, False, False))
        self.assertTrue((await self.call("GET", "/api/state"))["teams"]["enabled"])
        self.assertFalse((await self.settings(enabled=True, revision=out["revision"]))["changed"])      # on already: nothing to accept
        self.assertFalse((await self.settings(enabled=False))["enabled"])
        self.assertEqual([e["detail"] for e in await self.audit("team.settings")],
                         [{"enabled": True, "accepted_open_routes": ["ports", "shared_memory", "background_jobs"]}, {"enabled": False}])
        with mock.patch.object(teams, "OPEN_ROUTES", ()):           # once they are closed there is nothing to accept
            revision = await self.revision()
            self.assertEqual((await self.settings(enabled=True, revision=revision, dry_run=True))["open_routes"], [])
            self.assertTrue((await self.settings(enabled=True, revision=revision))["enabled"])

    async def test_a_stored_on_has_no_effect_and_off_always_works(self):
        switch = mock.patch.object(teams, "UI_AVAILABLE", False)
        switch.start()
        self.addCleanup(switch.stop)
        nova, iris = await self.make("Nova", "Iris")
        await self.unit("Coding", member_ids=[nova, iris])
        self.db.set_setting("team_enabled", "1")
        self.assertFalse((await self.teams())["enabled"])
        self.assertFalse((await self.call("GET", "/api/state"))["teams"]["enabled"])
        self.assertFalse((await self.call("GET", f"/api/teams/links?from={nova}&to={iris}"))["enabled"])
        self.assertEqual(Policy(teams.load(self.db)).decide(nova, iris, "note", ()).reason, "off")
        with mock.patch.object(teams, "UI_AVAILABLE", True):        # as in a version with the page
            self.assertTrue(Policy(teams.load(self.db)).decide(nova, iris, "note", ()))
        for dry_run in (True, False, False):                        # without a revision, and also when it is off already
            out = await self.settings(enabled=False, dry_run=dry_run)
            self.assertEqual((out["enabled"], out["available"]), (False, False))
        self.assertIsNone(self.db.get_setting("team_enabled"))
        self.assertEqual([e["detail"] for e in await self.audit("team.settings")], [{"enabled": False}])

    async def test_limits(self):
        revision = await self.revision()
        self.plain(await self.settings(limits={"hops": 3}, expect=400))
        self.refused(await self.settings(limits={"hops": 3}, revision=revision + 1, expect=409), "stale_revision")
        self.refused(await self.settings(limits={"hops": 3}, enabled=False, revision=revision + 1, expect=409), "stale_revision")
        shown = await self.settings(limits={"hops": 3, "parallel_runs": 2}, revision=revision, dry_run=True)
        self.assertEqual((shown["limits"]["hops"]["value"], self.stored()["settings"]), (3, []))
        out = await self.settings(limits={"hops": 3, "parallel_runs": 2}, revision=revision)
        self.assertEqual((out["changed"], out["revision"], out["limits"]["hops"]), (True, revision + 1, {"value": 3, "default": 8, "min": 1, "max": 20}))
        out = await self.settings(limits={"hops": None, "parallel_runs": 2}, revision=revision + 1)
        self.assertEqual({k: v["value"] for k, v in out["limits"].items() if v["value"] != v["default"]}, {"parallel_runs": 2})
        self.assertFalse((await self.settings(limits={"parallel_runs": 2}, revision=revision + 2))["changed"])
        for limits in ({"hops": 0}, {"hops": 21}, {"hops": "8"}, {"hops": 2.5}, {"no_such_limit": 1}, [], "x",
                       {"hops": float("inf")}, {"hops": float("nan")}, {"hops": 10**30}, {"\ud800": 1}):
            self.plain(await self.settings(limits=limits, revision=revision + 2, expect=400))
        self.plain(await self.settings(expect=400))
        self.plain(await self.settings(enabled="yes", expect=400))

    async def test_every_default_is_within_its_range(self):
        for name, (default, low, high) in teams.LIMITS.items():
            self.assertTrue(0 < low <= default <= high, name)
        self.assertEqual((teams.MAX_PROGRAMS, teams.MAX_PAIRS), (programs.MAX_PROGRAMS, 2016))


class ProgramTests(TeamCase):
    """Programs that come and go. SQLite gives the highest id out again after a delete."""
    def about(self, program_id):
        db = self.db
        return [db.q("SELECT * FROM team_members WHERE program_id=?", (program_id,)),
                db.q("SELECT id FROM team_units WHERE manager_id=?", (program_id,)),
                db.q("SELECT id FROM team_rules WHERE (from_kind='program' AND from_id=?) OR (to_kind='program' AND to_id=?)", (program_id,) * 2),
                db.q("SELECT * FROM team_reach WHERE low_id=? OR high_id=?", (program_id,) * 2)]

    async def company(self):
        nova, iris = await self.make("Nova", "Iris")
        vault, = await self.make("Vault", allow_internet=False)
        await self.change({"op": "unit.add", "name": "Coding", "manager_id": vault, "member_ids": [nova, iris]},
                          {"op": "unit.add", "name": "Sales", "member_ids": [vault, nova]},
                          allow(program(iris), program(vault)), deny(program(vault), program(iris), ["task"]))
        await self.confirm([nova, vault], [iris, vault])
        # Units have ids of their own: this rule is about unit 3, not about program 3.
        third = (await self.change({"op": "unit.add", "name": "Third"}))["created"]["unit_ids"][0]
        self.assertEqual(third, vault)
        await self.change(deny(unit(third), program(nova)))
        return nova, iris, vault

    async def test_a_deleted_program_leaves_nothing_behind(self):
        nova, iris, vault = await self.company()
        self.assertTrue(all(self.about(vault)))
        revision, events = await self.revision(), self.listen()
        await self.call("DELETE", f"/api/programs/{vault}")
        self.assertEqual(self.about(vault), [[], [], [], []])
        out = await self.teams()
        self.assertEqual((out["revision"], out["problem"], out["needs_you"]), (revision + 1, None, 0))
        self.assertEqual([(u["name"], u["manager_id"], u["member_ids"]) for u in out["units"]],
                         [("Coding", None, [nova, iris]), ("Sales", None, [nova]), ("Third", None, [])])
        self.assertEqual([(r["from"], r["to"]) for r in out["rules"]], [(unit(3), program(nova))])
        kinds = [kind for kind, _ in events(None) if kind in ("program.deleted", "teams.updated")]
        self.assertEqual(kinds, ["program.deleted", "teams.updated"])
        # A save that was prepared before is refused.
        self.refused(await self.change({"op": "unit.starter"}, revision=revision, expect=409), "stale_revision")
        again, = await self.make("Another", allow_internet=False)
        self.assertEqual(again, vault)
        self.assertEqual(self.about(again), [[], [], [], []])
        self.assertEqual({k for k in await self.links() if again in k}, set())

    async def test_a_failed_delete_changes_nothing(self):
        _, _, vault = await self.company()
        before = self.stored()
        self.h.ctx.gridctl.backend.fail["program-delete"] = "userdel busy"
        await self.call("DELETE", f"/api/programs/{vault}", expect=502)
        self.assertEqual(self.stored(), before)

    async def test_a_failed_create_leaves_nothing_behind(self):
        nova, = await self.make("Nova")
        coding = await self.unit("Coding", member_ids=[nova])
        backend, doomed = self.h.ctx.gridctl.backend, nova + 1
        run = backend.run

        async def slow(cmd, args, stdin):
            if cmd == "program-create":         # the program is in the list already, so the user can use it
                self.h.ctx.teams.change({"revision": teams.revision(self.db), "changes": [
                    {"op": "member.add", "unit_id": coding, "program_id": doomed}, allow(program(nova), program(doomed))]})
                self.assertEqual(len(self.about(doomed)[0]), 1)
            return await run(cmd, args, stdin)
        events = self.listen()
        with mock.patch.object(backend, "run", slow):
            backend.fail["program-create"] = "useradd exploded"
            self.plain(await self.call("POST", "/api/programs", {"name": "Doomed"}, expect=502))
        backend.fail.clear()
        self.assertEqual(self.about(doomed), [[], [], [], []])
        self.assertEqual([r["program_id"] for r in self.stored()["team_programs"]], [nova])
        self.assertEqual(len(events()), 2)                  # once for the change, once for the program that is gone
        again, = await self.make("Fine")
        self.assertEqual((again, self.about(again)), (doomed, [[], [], [], []]))

    async def test_who_an_id_belongs_to_is_noted(self):
        nova, iris = await self.make("Nova", "Iris")
        rows = self.db.q("SELECT id, slug, created_at FROM programs ORDER BY id")
        self.assertEqual([(r["program_id"], r["slug"], r["created_at"]) for r in self.stored()["team_programs"]],
                         [(r["id"], r["slug"], r["created_at"]) for r in rows])
        self.assertEqual([r["id"] for r in rows], [nova, iris])


class StartTests(unittest.TestCase):
    """What the start does after another version has changed the programs (``teams.reconcile``)."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctt-teams-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.open()
        for program_id, slug in ((1, "nova"), (2, "iris"), (3, "vault")):
            self.db.x("INSERT INTO programs(id, slug, name, created_at) VALUES(?,?,?,?)", (program_id, slug, slug.title(), "T%d" % program_id))
            teams.add_program(self.db, program_id, slug, "T%d" % program_id)
        self.db.x("INSERT INTO team_units(name, template, manager_id, position) VALUES('Coding', 'managers', 3, 1)")
        for program_id in (1, 2, 3):
            self.db.x("INSERT INTO team_members VALUES(1, ?)", (program_id,))
        self.db.x("INSERT INTO team_rules(effect, from_kind, from_id, to_kind, to_id, kinds) VALUES('deny', 'program', 1, 'program', 3, '*')")
        self.db.x("INSERT INTO team_rules(effect, from_kind, from_id, to_kind, to_id, kinds) VALUES('deny', 'program', 1, 'program', 2, '*')")
        self.db.x("INSERT INTO team_reach VALUES(2, 3, 'f', 'T')")

    def open(self):
        db = Database(self.tmp / "cybertron.db")
        self.addCleanup(db.close)
        return db

    def dump(self, db):
        return {table: db.q(f"SELECT * FROM {table} ORDER BY 1, 2") for table in TABLES} | {"revision": teams.revision(db)}

    def again(self, *statements):
        for sql in statements:
            self.db.x(sql)
        self.db.close()
        self.db = self.open()
        return self.dump(self.db)

    def test_nothing_happened(self):
        before = self.dump(self.db)
        self.assertEqual(self.again(), before)
        self.assertEqual(self.again("UPDATE programs SET name='Renamed', allow_internet=1 WHERE id=3"), before)

    def test_deleted_and_created(self):
        after = self.again("DELETE FROM programs WHERE id=3", "INSERT INTO programs(id, slug, created_at) VALUES(9, 'new', 'T9')")
        self.assertEqual([r["program_id"] for r in after["team_programs"]], [1, 2, 9])
        self.assertEqual([r["program_id"] for r in after["team_members"]], [1, 2])
        self.assertEqual(([u["manager_id"] for u in after["team_units"]], [r["to_id"] for r in after["team_rules"]], after["team_reach"]),
                         ([None], [2], []))
        self.assertEqual(after["revision"], 1)
        self.assertEqual(teams.load(self.db).problems, [])

    def test_the_id_belongs_to_another_program_now(self):
        for change in ("slug='other'", "created_at='T4'"):
            with self.subTest(change):
                after = self.again(f"UPDATE programs SET {change} WHERE id=3")
                self.assertEqual([r["program_id"] for r in after["team_members"]], [1, 2])
                self.assertEqual(after["team_reach"], [])
                row = self.db.one("SELECT slug, created_at FROM programs WHERE id=3")
                self.assertEqual((after["team_programs"][2]["slug"], after["team_programs"][2]["created_at"]), (row["slug"], row["created_at"]))
                self.db.x("INSERT INTO team_members VALUES(1, 3)")
                self.db.x("INSERT INTO team_reach VALUES(2, 3, 'f', 'T')")

    def test_rows_that_mean_nothing(self):
        """Nobody can name these in a request, so the start removes them. It must not fail over them."""
        before = self.dump(self.db)
        after = self.again(
            "INSERT INTO team_members VALUES(1, NULL), (NULL, 1), (NULL, NULL), (1, 'x'), (77, 1)",
            "INSERT INTO team_reach VALUES(NULL, 2, 'f', 'T'), (1, NULL, 'f', NULL), ('x', 2, 'f', 'T'), (3, 2, 'f', 'T'), (2, 2, 'f', '')")
        self.assertEqual(after, before)
        # A rule or a manager stays, because the user can see it and deal with it. Without the rule that
        # forbids something, a link would open; and an unreadable one says no to everything until then.
        after = self.again(
            "INSERT INTO team_rules(effect, from_kind, from_id, to_kind, to_id, kinds) VALUES('deny', 'program', NULL, 'program', 1, '*'), "
            "('deny', 'program', 'zz', 'program', 1, '*'), ('deny', 'program', 2, 'program', 'zz', '*')",
            "INSERT INTO team_units(name, template, manager_id, position) VALUES('Sales', 'none', 'zz', 2)")
        self.assertEqual(teams.load(self.db).problems, ['The unit "Sales" cannot be read.', *("Rule %d cannot be read." % n for n in (3, 4, 5))])
        self.assertEqual((after["revision"], len(after["team_rules"])), (before["revision"], 5))

    def test_a_noted_program_that_is_gone(self):
        before = self.dump(self.db)
        after = self.again("INSERT INTO team_programs(program_id, slug, created_at) VALUES(50, 'gone', 'T50')")
        self.assertEqual(after, {**before, "revision": before["revision"] + 1})

    def test_bytes_that_are_no_text(self):
        self.db.x("UPDATE programs SET slug=CAST(? AS TEXT) WHERE id=3", (b"va\xffult",))
        after = self.again()                # must not fail: the program is another one now, as with any other slug
        self.assertEqual(([r["program_id"] for r in after["team_members"]], after["team_programs"][2]["slug"]), ([1, 2], "va\ufffdult"))
        self.assertEqual(self.again(), after)

    def test_rows_of_a_program_nobody_noted(self):
        after = self.again("INSERT INTO team_members VALUES(1, 50)", "DELETE FROM team_programs WHERE program_id=1")
        self.assertEqual([r["program_id"] for r in after["team_members"]], [2, 3])       # 1 was not proven to be the same one
        self.assertEqual([r["program_id"] for r in after["team_programs"]], [1, 2, 3])

    def test_an_id_is_never_used_twice(self):
        self.again("DELETE FROM team_units", "DELETE FROM team_rules")
        for table, first in (("team_units", 2), ("team_rules", 3)):
            self.assertEqual(self.db.x(f"INSERT INTO {table}(created_at) VALUES('x')"), first)


class ErrorTests(TeamCase):
    async def test_errors_of_other_routes_are_as_before(self):
        for method, path, body, status in (
                ("POST", "/api/programs", {}, 400), ("GET", "/api/programs/99", None, 404), ("DELETE", "/api/providers/99", None, 404),
                ("GET", "/api/nothing", None, 404), ("DELETE", "/api/teams", None, 405),
                ("POST", "/api/programs", {"name": "X", "max_steps": float("inf")}, 400)):
            self.plain(await self.call(method, path, body, expect=status))
        self.h.runtime.kill = True
        nova, = await self.make("Nova")
        self.plain(await self.call("POST", f"/api/programs/{nova}/messages", {"text": "x"}, expect=409))

    async def test_a_runtime_error_can_carry_a_code(self):
        class Refused(RuntimeError):
            status, code = 403, "always_refused"

        class Protocol(RuntimeError):
            status, code = 502, -32000

        class NoStatus(RuntimeError):
            code = "ignored"

        for exc, status, code in ((Refused("no"), 403, "always_refused"), (Protocol("x"), 502, None), (NoStatus("x"), 409, None),
                                  (ApiError(409, "x", code="stale_revision"), 409, "stale_revision")):
            async def fail(error=exc):
                raise error
            with self.assertRaises(ApiError) as caught:
                await runtime_call(fail())
            self.assertEqual((caught.exception.status, caught.exception.code), (status, code))


class AccessTests(unittest.IsolatedAsyncioTestCase):
    ROUTES = (("GET", "/api/teams"), ("GET", "/api/teams/links"), ("POST", "/api/teams/changes"), ("PUT", "/api/teams/settings"),
              ("POST", "/api/teams/reach"))

    async def test_login_csrf_header_and_origin(self):
        h = await Harness.start(login=False)
        self.addAsyncCleanup(h.close)
        for method, path in self.ROUTES:
            await h.call(method, path, {} if method != "GET" else None, expect=401)
        await h.setup_and_login()
        for method, path in self.ROUTES:
            if method == "GET":
                await h.call(method, path)
                continue
            for headers in ({}, {**H, "Origin": "https://evil.example"}):
                await h.call(method, path, {"changes": [{"op": "unit.starter"}], "revision": 0}, headers=headers, expect=403)
        self.assertEqual(h.ctx.db.q("SELECT * FROM team_units"), [])

    async def test_host_is_checked(self):
        h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(h.close)
        for method, path in self.ROUTES:
            await h.call(method, path, {} if method != "GET" else None, headers={**H, "Host": "evil.example"}, expect=421)


if __name__ == "__main__":
    unittest.main()
