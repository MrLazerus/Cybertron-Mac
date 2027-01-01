"""The version before program teams on a database that has them, and this version after it (SPEC
Deviations "Program teams").

An upgrade that fails starts the old version again, and somebody can go back by hand. The old code
comes from the git history and runs in processes of its own, with a simulated grid and the fake model.
Without that commit (a copy without history, a shallow clone) there is nothing to run: the tests are
skipped and say so. ``pytest -rP tests/test_team_compat.py`` shows which version they used.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import check_compat
from check_compat import call, grid, new_program, run_program

REPO = Path(__file__).resolve().parent.parent
# The last commit without program teams. Both builds share this file, and each has one of the two.
PREVIOUS = ("d97f455f9716aa8b8075cf722ca07ab9d7f81367", "fc5bfa291eba7907c4a2b7108f5a995bcb629709")
TABLES = ("team_programs", "team_units", "team_members", "team_rules", "team_reach")


def previous() -> str | None:
    for commit in PREVIOUS:
        with contextlib.suppress(check_compat.Failed, OSError):
            return check_compat.commit_of(REPO, commit)
    return None


def program(ref: int) -> dict:
    return {"kind": "program", "id": ref}


class CompatCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commit = previous()
        if commit is None:
            raise unittest.SkipTest("the version before program teams is not in this clone")
        cls.tmp = Path(tempfile.mkdtemp(prefix="ct-teams-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.old = check_compat.unpack(REPO, commit, cls.tmp / "old")
        # It really is a version that knows nothing of teams.
        assert (cls.old / "server" / "cybertron" / "app.py").is_file()
        assert not (cls.old / "server" / "cybertron" / "teams.py").exists()
        cls.commit = commit


class InBetweenTests(CompatCase):
    """Everything the older version can do to the programs while it does not see their teams."""

    def setUp(self):
        self.data = self.tmp / "data"
        self.data.mkdir()

    def tables(self) -> dict:
        """The team tables and settings as they are in the file. Only while no server runs."""
        with contextlib.closing(sqlite3.connect(self.data / "grid.db")) as db:
            out = {name: db.execute(f"SELECT * FROM {name} ORDER BY 1, 2").fetchall() for name in TABLES}
            out["settings"] = db.execute("SELECT key, value FROM settings WHERE key LIKE 'team_%' ORDER BY key").fetchall()
        return out

    @staticmethod
    def links(port: int) -> set[tuple[int, int]]:
        return {(link["from"], link["to"]) for link in call(port, "GET", "/api/teams/links")["links"]}

    @staticmethod
    def provider(port: int, name: str, model_port: int, default: bool) -> int:
        made = call(port, "POST", "/api/providers", {
            "name": name, "base_url": "http://127.0.0.1:%d/v1" % model_port, "model": "mock-1",
            "api_key": check_compat.MODEL_KEY, "is_default": default})
        return made.get("provider", made)["id"]

    def test_the_old_version_works_and_the_new_one_tidies_up_after_it(self):
        with check_compat.model(REPO, self.tmp / "model-1") as one, check_compat.model(REPO, self.tmp / "model-2") as two:
            # 1. This version: a company.
            with grid(REPO, self.data) as port:
                main, other = self.provider(port, "Main", one, True), self.provider(port, "Other", two, False)
                nova, iris, atlas, vault, scout, last = [new_program(port, name, None) for name in (
                    "Nova", "Iris", "Atlas", "Vault", "Scout", "Last")]
                call(port, "PUT", "/api/programs/%d" % vault, {"allow_internet": False, "provider_id": main})
                made = call(port, "POST", "/api/teams/changes", {"revision": 0, "changes": [
                    {"op": "unit.add", "name": "Coding", "purpose": "Code", "manager_id": nova, "member_ids": [iris, atlas, scout, last]},
                    {"op": "unit.add", "name": "Sales", "manager_id": last, "member_ids": [vault, iris], "template": "managers"},
                    {"op": "rule.add", "effect": "allow", "from": program(nova), "to": program(vault), "kinds": ["task"]},
                    {"op": "rule.add", "effect": "allow", "from": program(last), "to": program(nova), "kinds": ["task"]},
                    {"op": "rule.add", "effect": "deny", "from": program(scout), "to": program(iris)},
                    {"op": "cut", "from": program(atlas), "to": program(iris)}]})
                call(port, "POST", "/api/teams/reach", {"pairs": [
                    {"program_ids": w["program_ids"], "fingerprint": w["fingerprint"]} for w in made["waiting"]]})
                before, links = call(port, "GET", "/api/teams"), self.links(port)
                self.assertEqual([(c["program_ids"], c["valid"]) for c in before["confirmations"]["given"]],
                                 [([nova, vault], True), ([vault, last], True)])
                self.assertTrue({(nova, iris), (nova, vault), (last, vault), (scout, atlas), (last, nova)} <= links)
            stored = self.tables()

            # 2. The older one: it starts, does not see any of it, and everything it offers works.
            with grid(self.old, self.data) as port:
                with self.assertRaisesRegex(check_compat.Failed, "GET /api/teams answered 404"):
                    call(port, "GET", "/api/teams")
                self.assertNotIn("teams", call(port, "GET", "/api/state"))
                call(port, "DELETE", "/api/programs/%d" % last)             # the newest: its id is free again
                self.assertEqual(new_program(port, "Replacement", None), last)
                call(port, "DELETE", "/api/programs/%d" % scout)
                newcomer = new_program(port, "Newcomer", None)
                self.assertGreater(newcomer, last)
                call(port, "POST", "/api/programs/%d/pause" % atlas)
                call(port, "POST", "/api/programs/%d/resume" % atlas)
                run_program(port, iris, "before-reset")
                call(port, "POST", "/api/programs/%d/reset" % iris)
                call(port, "POST", "/api/kill", {"on": True})
                call(port, "POST", "/api/kill", {"on": False})
                call(port, "PUT", "/api/programs/%d" % iris, {"allow_internet": False})
                call(port, "PUT", "/api/providers/%d" % other, {"is_default": True})
                run_program(port, nova, "old-run")
            with grid(self.old, self.data) as port:                          # and once more, after a restart
                run_program(port, last, "old-again")
                seen = {p["id"]: p["name"] for p in call(port, "GET", "/api/programs")["programs"]}
                self.assertEqual(seen, {nova: "Nova", iris: "Iris", atlas: "Atlas", vault: "Vault", last: "Replacement",
                                        newcomer: "Newcomer"})
            self.assertEqual(self.tables(), stored)                          # it has not touched any of it

            # 3. This version again: line by line what the design says about its start.
            with grid(REPO, self.data) as port:
                after, now = call(port, "GET", "/api/teams"), self.links(port)
                self.assertEqual((after["problem"], after["enabled"]), (None, False))
                # Created a program: it is noted, and has no links.
                # Deleted one and created another with the same id: nothing of the first is left.
                self.assertFalse({pair for pair in now if newcomer in pair or last in pair})
                # Deleted a program: what belonged to it is gone. The rest stays as it was.
                self.assertEqual([(u["name"], u["purpose"], u["template"], u["manager_id"], u["member_ids"]) for u in after["units"]], [
                    ("Coding", "Code", "managers_peers", nova, [iris, atlas]), ("Sales", "", "managers", None, [iris, vault])])
                keep = [r for r in before["rules"] if not {scout, last} & {r["from"]["id"], r["to"]["id"]}]
                self.assertEqual((len(before["rules"]), after["rules"]), (5, keep))
                self.assertEqual([(r["effect"], r["from"]["id"], r["to"]["id"]) for r in keep],
                                 [("allow", nova, vault), ("deny", atlas, iris), ("deny", iris, atlas)])
                self.assertEqual(after["revision"], before["revision"] + 2)
                # Changed a program and the default provider: what was confirmed is not true any more, and what was
                # open between equals is not open now. The user is told.
                self.assertEqual([(c["program_ids"], c["valid"]) for c in after["confirmations"]["given"]], [([nova, vault], False)])
                self.assertEqual([(c["program_ids"], [d["what"] for d in c["differs"]], c["lapsed"]) for c in after["confirmations"]["open"]], [
                    ([nova, iris], ["internet"], True), ([nova, vault], ["internet", "provider"], True)])
                self.assertEqual((after["needs_you"], call(port, "GET", "/api/state")["teams"]["needs_you"]), (2, 2))
                self.assertEqual(now, {(nova, atlas), (atlas, nova)})
                # Paused and resumed, RESET, kill: nothing to see.
                shown = {p["id"]: p for p in call(port, "GET", "/api/programs")["programs"]}
                self.assertFalse(shown[atlas]["paused"] or call(port, "GET", "/api/state")["kill"])

                # And it all still works: confirm, change, run.
                call(port, "POST", "/api/teams/reach", {"pairs": [
                    {"program_ids": w["program_ids"], "fingerprint": w["fingerprint"]} for w in after["confirmations"]["open"]]})
                call(port, "POST", "/api/teams/changes", {"revision": after["revision"], "changes": [
                    {"op": "member.add", "unit_id": after["units"][0]["id"], "program_id": newcomer}]})
                self.assertTrue({(nova, iris), (nova, vault), (nova, newcomer), (newcomer, atlas)} <= self.links(port))
                run_program(port, newcomer, "new-run")
            tables = self.tables()
            self.assertEqual([row[0] for row in tables["team_programs"]], [nova, iris, atlas, vault, last, newcomer])
            self.assertEqual({row[1] for row in tables["team_programs"] if row[0] == last}, {"replacement"})
        print("the previous version was %s" % self.commit)


class ReleaseCheckTests(CompatCase):
    def test_the_check_that_every_release_gets(self):
        """scripts/check_compat.py, whose data has a unit, a cut and a confirmation: the older version on the
        data of this one, after a rollback, and on a grid that this one made."""
        check_compat.compare(self.old, REPO, self.tmp / "grid")
        print("the previous version was %s" % self.commit)


if __name__ == "__main__":
    unittest.main()
