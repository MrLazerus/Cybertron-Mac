"""Older versions on a database with program teams and messages, and this version after them (SPEC
Deviations "Program teams").

An upgrade that fails starts the old version again, and somebody can go back by hand. The old code
comes from the git history and runs in processes of its own, with a simulated grid and the fake model:
the last version that knows nothing of teams, the one that knows the organisation but no messages, and
the one that knows messages but neither tasks that a program gives nor the user's list. Without such a
commit (a copy without history, a shallow clone) there is nothing to run: its tests are skipped and say
so. ``pytest -rP tests/test_team_compat.py`` shows which versions they used.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import check_compat
from check_compat import call, grid, new_program, run_program

REPO = Path(__file__).resolve().parent.parent
# The last commit without program teams, the last one without messages between programs, and the last one
# without tasks and the user's list. Both builds share this file, and each has one of the two in every pair.
BEFORE_TEAMS = ("1b43068aacbc1fd2135737c1b745c5366830c493", "c92a5fe9f53ff431e3cffa17da91f55a20a54a68")
BEFORE_MESSAGES = ("5a4b60d560c89ca14c0bd6bc521b02d63acaa1f3", "86ac549c77825a86f9cab4c63255b6a18d97fea6")
BEFORE_MANAGERS = ("9eeaf86e789854c6d6d522ec1e4aace4d8a8264d", "e16081836a0f2bab3211abdd4c09d08bedc534d7")
TABLES = ("team_programs", "team_units", "team_members", "team_rules", "team_reach")
MESSAGE_TABLES = ("team_links", "team_chains", "team_runs", "team_messages", "team_opened", "team_exposure", "team_passes", "team_known")
MANAGER_TABLES = ("team_escalations",)
# What the user answers to the items on their list, and nobody else says.
ANSWERS = {name: "answer-%s-zq" % name for name in ("first", "second", "third")}
# This server with the one constant changed that takes messages away from everybody, as in a build without the pages.
SWITCHED_OFF = ("-c", "import sys; from cybertron import teams; teams.UI_AVAILABLE = False; from cybertron.__main__ import main; sys.exit(main([]))")


def program(ref: int) -> dict:
    return {"kind": "program", "id": ref}


def words(name: str) -> str:
    """What this program writes to others, and nobody else says."""
    return "words-of-%s-zq" % name.lower()


class CompatCase:
    commits: tuple[str, str]
    knows_teams: bool
    knows_messages: bool = False
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for commit in cls.commits:
            with contextlib.suppress(check_compat.Failed, OSError):
                cls.commit = check_compat.commit_of(REPO, commit)
                break
        else:
            raise unittest.SkipTest("the version to compare with is not in this clone")
        cls.tmp = Path(tempfile.mkdtemp(prefix="ct-teams-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.old = check_compat.unpack(REPO, cls.commit, cls.tmp / "old")
        # It really is a version that does not know what this test is about.
        server = cls.old / "server" / "cybertron"
        assert (server / "app.py").is_file() and "team_escalations" not in (server / "db.py").read_text(encoding="utf-8")
        assert (server / "teams.py").exists() == cls.knows_teams
        assert (server / "team_messages.py").exists() == cls.knows_messages

    def test_the_check_that_every_release_gets(self):
        """scripts/check_compat.py, whose data has a unit, a cut and a confirmation: the older version on the
        data of this one, after a rollback, and on a grid that this one made."""
        check_compat.compare(self.old, REPO, self.tmp / "grid")
        print("the previous version was %s" % self.commit)

    # -- everything the older version can do to the programs while it does not see their messages -----
    def tables(self, names: tuple[str, ...]) -> dict:
        """These tables and the settings of the teams as they are in the file. Only while no server runs."""
        with contextlib.closing(sqlite3.connect(self.data / "grid.db")) as db:
            out = {name: db.execute(f"SELECT * FROM {name} ORDER BY 1, 2").fetchall() for name in names}
            out["settings"] = db.execute("SELECT key, value FROM settings WHERE key LIKE 'team_%' AND key!='team_revision' ORDER BY key").fetchall()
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

    @staticmethod
    def until(check, what: str):
        end = time.monotonic() + 30
        while not check():
            if time.monotonic() > end:
                raise check_compat.Failed("it never came to this: " + what)
            time.sleep(0.05)

    @staticmethod
    def states(port: int) -> list[tuple]:
        """Every message: (kind, sender, receiver, state), oldest first."""
        log = call(port, "GET", "/api/teams/messages?limit=100")["messages"]
        return [(m["kind"], (m["from"] or {}).get("name"), (m["to"] or {}).get("name"), m["state"]) for m in reversed(log)]

    @staticmethod
    def speech(name: str) -> str:
        """IDENTITY.md with the script for the runs that other programs start."""
        return ("# %s\n\n```mock-team\n!tool team_inbox {}\n!tool team_reply {\"message_id\": \"$REQUEST\", \"outcome\": \"answered\", "
                "\"text\": \"%s\"}\n!say read it\n```\n" % (name, words(name)))

    def sends(self, port: int, sender: int, name: str, *messages: tuple[str, str], before: str = "", refused: bool = False) -> None:
        """The user tells a program to send these messages: (to, kind)."""
        known = len(self.states(port)) - (len(messages) if refused else 0)
        lines = ["!tool team_send " + json.dumps({"to": to, "kind": kind, "subject": "About " + words(name), "text": words(name)})
                 for to, kind in messages]

        def finished() -> int:
            return sum(m["content"] == "sent" for m in call(port, "GET", "/api/programs/%d/messages?limit=500" % sender)["messages"])
        earlier = finished()
        call(port, "POST", "/api/programs/%d/messages" % sender, {"text": "\n".join([before, *lines, "!say sent"]).strip()})
        self.until(lambda: finished() > earlier, "%s has finished" % name)
        self.until(lambda: len(self.states(port)) >= known + len(messages), "%s has sent its messages" % name)
        self.until(lambda: self.idle(port), "every program is idle")

    @staticmethod
    def idle(port: int) -> bool:
        return all(p["status"] in ("idle", "paused") for p in call(port, "GET", "/api/programs")["programs"])

    def does(self, port: int, program: int, name: str, *tools: tuple[str, dict]) -> None:
        """The user tells a program to use these tools, one after the other."""
        def finished() -> int:
            return sum(m["content"] == "sent" for m in call(port, "GET", "/api/programs/%d/messages?limit=500" % program)["messages"])
        earlier = finished()
        lines = ["!tool %s %s" % (tool, json.dumps(args)) for tool, args in tools]
        call(port, "POST", "/api/programs/%d/messages" % program, {"text": "\n".join([*lines, "!say sent"])})
        self.until(lambda: finished() > earlier, "%s has finished" % name)
        self.until(lambda: self.idle(port), "every program is idle")

    @staticmethod
    def item(port: int, entry: dict) -> dict:
        """An item of the user's list as it is now, also after it has ended."""
        return next(e for e in call(port, "GET", "/api/teams/chains/%d" % entry["chain_id"])["escalations"] if e["id"] == entry["id"])

    @staticmethod
    def said_by_the_user(port: int, program: int) -> list[str]:
        return [m["content"] for m in call(port, "GET", "/api/programs/%d/messages?limit=500" % program)["messages"] if m["role"] == "user"]

    def sent_to_models(self, *ports: int) -> dict[str, str]:
        """{program: everything that was sent to a model for it} since the last reset of the fake models."""
        out: dict[str, str] = {}
        for port in ports:
            for entry in call(port, "GET", "/_mock/requests")["requests"]:
                system = next((m["content"] for m in entry["body"]["messages"] if m["role"] == "system"), "")
                name = system.split("You are **", 1)[1].split("**", 1)[0] if "You are **" in system else ""
                out[name] = out.get(name, "") + json.dumps(entry["body"])
        return out

    def test_the_old_version_works_and_the_new_one_tidies_up_after_it(self):
        self.data = self.tmp / "data"
        self.data.mkdir()
        with check_compat.model(REPO, self.tmp / "model-1") as one, check_compat.model(REPO, self.tmp / "model-2") as two:
            # 1. This version: a company, and messages in every state that lasts.
            with grid(REPO, self.data) as port:
                main, other = self.provider(port, "Main", one, True), self.provider(port, "Other", two, False)
                nova, iris, atlas, vault, scout, mara, lena, otto, last = [new_program(port, name, provider) for name, provider in (
                    ("Nova", None), ("Iris", None), ("Atlas", None), ("Vault", None), ("Scout", None),
                    ("Mara", main), ("Lena", main), ("Otto", main), ("Last", None))]
                for number, name in ((nova, "Nova"), (atlas, "Atlas"), (mara, "Mara"), (lena, "Lena"), (last, "Last")):
                    call(port, "PUT", "/api/programs/%d/brain/IDENTITY.md" % number, {"content": self.speech(name), "mode": "always"})
                call(port, "PUT", "/api/programs/%d" % vault, {"allow_internet": False, "provider_id": main})
                made = call(port, "POST", "/api/teams/changes", {"revision": 0, "changes": [
                    {"op": "unit.add", "name": "Coding", "purpose": "Code", "manager_id": nova, "member_ids": [iris, atlas, scout, last]},
                    {"op": "unit.add", "name": "Sales", "manager_id": last, "member_ids": [vault, iris], "template": "managers"},
                    {"op": "unit.add", "name": "Design", "member_ids": [mara, lena, otto]},
                    {"op": "rule.add", "effect": "allow", "from": program(nova), "to": program(vault), "kinds": ["task"]},
                    {"op": "rule.add", "effect": "allow", "from": program(last), "to": program(nova), "kinds": ["task"]},
                    {"op": "rule.add", "effect": "deny", "from": program(scout), "to": program(iris)},
                    {"op": "cut", "from": program(atlas), "to": program(iris)}]})
                call(port, "POST", "/api/teams/reach", {"pairs": [
                    {"program_ids": w["program_ids"], "fingerprint": w["fingerprint"]} for w in made["waiting"]]})
                call(port, "PUT", "/api/teams/settings", {"revision": made["revision"], "enabled": True, "accept_open_routes": True})

                # Last writes to Nova, Nova reads it and asks Atlas, Atlas answers, Nova reads the answer.
                self.sends(port, last, "Last", ("nova", "note"))
                self.sends(port, nova, "Nova", ("atlas", "question"), before="!tool team_inbox {}")
                self.until(lambda: ("reply", "Atlas", "Nova", "opened") in self.states(port), "Nova has read the answer")
                self.sends(port, mara, "Mara", ("lena", "question"))
                self.until(lambda: ("reply", "Lena", "Mara", "opened") in self.states(port), "Mara has read the answer")
                self.until(lambda: self.idle(port), "every program is idle")
                # Two passes: for Nova, between two whose access will change, and for Mara, between two whose access stays.
                design = next(u["id"] for u in call(port, "GET", "/api/teams")["units"] if u["name"] == "Design")
                revision = call(port, "GET", "/api/teams")["revision"]
                call(port, "POST", "/api/teams/changes", {"revision": revision, "changes": [{"op": "cut", "from": program(lena), "to": program(otto)}]})
                self.sends(port, nova, "Nova", ("iris", "note"), refused=True)
                self.sends(port, mara, "Mara", ("otto", "note"), refused=True)
                wanted = [p for p in call(port, "GET", "/api/teams")["confirmations"]["open"] if p["type"] == "pass"]
                self.assertEqual([(p["program_ids"], p["carrier_id"]) for p in wanted], [([iris, atlas], nova), ([lena, otto], mara)])
                call(port, "POST", "/api/teams/reach", {"passes": [{k: p[k] for k in ("program_ids", "carrier_id", "fingerprint")} for p in wanted]})
                # Nova and Lena are held, so what they get now waits, and then a whole unit is paused.
                for held in (nova, lena):
                    call(port, "POST", "/api/programs/%d/stop" % held)
                self.sends(port, last, "Last", ("nova", "question"))
                self.sends(port, mara, "Mara", ("lena", "question"), ("otto", "note"))
                call(port, "POST", "/api/teams/units/%d/pause" % design)
                before, links, states = call(port, "GET", "/api/teams"), self.links(port), self.states(port)
                self.assertEqual([(c["program_ids"], c.get("carrier_id"), c["valid"]) for c in before["confirmations"]["given"]], [
                    ([nova, vault], None, True), ([vault, last], None, True), ([iris, atlas], nova, True), ([lena, otto], mara, True)])
                self.assertTrue({(nova, iris), (nova, vault), (last, vault), (scout, atlas), (last, nova), (mara, lena), (lena, mara)} <= links)
                self.assertEqual(states, [
                    ("note", "Last", "Nova", "opened"), ("question", "Nova", "Atlas", "answered"), ("reply", "Atlas", "Nova", "opened"),
                    ("question", "Mara", "Lena", "answered"), ("reply", "Lena", "Mara", "opened"),
                    ("question", "Last", "Nova", "waiting"), ("question", "Mara", "Lena", "waiting"), ("note", "Mara", "Otto", "waiting")])
                self.assertEqual({e["program_id"]: e["origin_ids"] for e in before["exposure"]},
                                 {nova: [atlas, last], atlas: [nova, last], mara: [lena], lena: [mara]})
                self.assertEqual((before["held"], before["paused_unit_ids"], before["activity"]["runs_last_day"]),
                                 ([{"program_id": nova, "reason": "stopped"}, {"program_id": lena, "reason": "stopped"}], [design], 4))
                # The models did get these texts, where they should.
                models = self.sent_to_models(one, two)
                for reader, writer in (("Atlas", "Nova"), ("Nova", "Atlas"), ("Nova", "Last"), ("Lena", "Mara"), ("Mara", "Lena")):
                    self.assertIn(words(writer), models[reader])
            stored = self.tables((*TABLES, *MESSAGE_TABLES, *MANAGER_TABLES))
            for model_port in (one, two):
                call(model_port, "POST", "/_mock/reset")

            # 2. The older one: it starts, and everything it offers works.
            with grid(self.old, self.data) as port:
                check_compat.enter_key_again(port, self.old)
                if self.knows_teams:
                    # It knows the company, and that messages cannot be switched on.
                    shown = call(port, "GET", "/api/teams")
                    self.assertEqual((shown["enabled"], shown["problem"], shown["units"]), (False, None, before["units"]))
                else:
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
                # The paused unit covers Lena and Otto. A version that knows no such pause can do with them what it
                # likes; one that does says why it leaves Lena paused.
                if self.knows_messages:
                    with self.assertRaisesRegex(check_compat.Failed, "answered 409: .*covered_by_unit"):
                        call(port, "POST", "/api/programs/%d/resume" % lena)
                else:
                    call(port, "POST", "/api/programs/%d/resume" % lena)
                    call(port, "POST", "/api/programs/%d/pause" % otto)
                    run_program(port, lena, "old-lena")
                run_program(port, atlas, "old-atlas")
                run_program(port, iris, "before-reset")
                call(port, "POST", "/api/programs/%d/reset" % iris)
                call(port, "POST", "/api/kill", {"on": True})
                call(port, "POST", "/api/kill", {"on": False})
                call(port, "PUT", "/api/programs/%d" % iris, {"allow_internet": False})
                call(port, "PUT", "/api/providers/%d" % other, {"is_default": True})
                run_program(port, nova, "old-run")
                if self.knows_teams:                                         # it can also make links, without a note of the providers
                    call(port, "POST", "/api/teams/changes", {"revision": call(port, "GET", "/api/teams")["revision"], "changes": [
                        {"op": "rule.add", "effect": "allow", "from": program(atlas), "to": program(newcomer), "kinds": ["note"]}]})
            with grid(self.old, self.data) as port:                          # and once more, after a restart
                run_program(port, last, "old-again")
                seen = {p["id"]: p["name"] for p in call(port, "GET", "/api/programs")["programs"]}
                self.assertEqual(seen, {nova: "Nova", iris: "Iris", atlas: "Atlas", vault: "Vault", mara: "Mara", lena: "Lena", otto: "Otto",
                                        last: "Replacement", newcomer: "Newcomer"})
            # It has not touched any of what it does not know.
            untouched = () if self.knows_messages else MESSAGE_TABLES if self.knows_teams else (*TABLES, *MESSAGE_TABLES)
            left = self.tables((*untouched, *MANAGER_TABLES))
            if self.knows_messages:
                del left["settings"]                                         # it counts what it ends
            self.assertEqual(left, {name: stored[name] for name in left})
            # What it sent to the models holds nothing that another program has written.
            models = self.sent_to_models(one, two)
            self.assertTrue({"Nova", "Atlas", "Iris", "Replacement", *(() if self.knows_messages else ("Lena",))} <= set(models))
            self.assertIn(words("Nova"), models["Nova"])                     # its own words, so this is not an empty check
            for reader, text in models.items():
                for writer in ("Nova", "Atlas", "Mara", "Lena", "Last"):
                    if writer != reader:
                        self.assertNotIn(words(writer), text, "%s got what %s has written" % (reader, writer))

            # 3. This version again: line by line what the design says about its start.
            with grid(REPO, self.data) as port:
                after, now = call(port, "GET", "/api/teams"), self.links(port)
                self.assertEqual((after["problem"], after["enabled"]), (None, True))
                # Created a program: it is noted, and has no links, but the one that a version which knows messages
                # has made for it, with a note of the providers.
                # Deleted one and created another with the same id: nothing of the first is left.
                made_by_old = {(atlas, newcomer)} if self.knows_messages else set()
                self.assertEqual({pair for pair in now if newcomer in pair or last in pair}, made_by_old)
                # Deleted a program: what belonged to it is gone. The rest stays as it was.
                self.assertEqual([(u["name"], u["purpose"], u["template"], u["manager_id"], u["member_ids"]) for u in after["units"]], [
                    ("Coding", "Code", "managers_peers", nova, [iris, atlas]), ("Sales", "", "managers", None, [iris, vault]),
                    ("Design", "", "managers_peers", None, [mara, lena, otto])])
                keep = [r for r in before["rules"] if not {scout, last} & {r["from"]["id"], r["to"]["id"]}]
                rules = [r for r in after["rules"] if r["to"]["id"] != newcomer]
                self.assertEqual((len(before["rules"]), rules, len(after["rules"])), (7, keep, len(keep) + self.knows_teams))
                self.assertEqual([(r["effect"], r["from"]["id"], r["to"]["id"]) for r in keep], [
                    ("allow", nova, vault), ("deny", atlas, iris), ("deny", iris, atlas), ("deny", lena, otto), ("deny", otto, lena)])
                self.assertEqual(after["revision"], before["revision"] + 2 + self.knows_teams)
                # Changed a program and the default provider: what was confirmed is not true any more, and what was
                # open between equals is not open now, also where both moved to the other provider. The user is told.
                given, waits = after["confirmations"]["given"], [c for c in after["confirmations"]["open"] if c["type"] == "reach"]
                self.assertEqual([(c["program_ids"], c.get("carrier_id"), c["valid"]) for c in given], [
                    ([nova, vault], None, False), ([iris, atlas], nova, False), ([lena, otto], mara, True)])
                expected = [([nova, iris], ["internet"], True), ([nova, atlas], [], True), ([nova, vault], ["internet", "provider"], True)]
                self.assertEqual([(c["program_ids"], [d["what"] for d in c["differs"]], c["lapsed"]) for c in waits if newcomer not in c["program_ids"]], expected)
                moved = {c["program_id"]: (c["from"]["address"], c["to"]["address"]) for c in waits[1]["provider_changed"]}
                self.assertEqual(moved, dict.fromkeys((nova, atlas), ("http://127.0.0.1:%d/v1" % one, "http://127.0.0.1:%d/v1" % two)))
                # A link that a version without messages made waits too: nobody has noted where its text goes.
                self.assertEqual([(c["program_ids"], [(p["program_id"], p["from"]) for p in c["provider_changed"]]) for c in waits if newcomer in c["program_ids"]],
                                 [([atlas, newcomer], [(atlas, None), (newcomer, None)])] if self.knows_teams and not self.knows_messages else [])
                self.assertEqual(now, {(mara, lena), (lena, mara), (mara, otto), (otto, mara)} | made_by_old)
                # RESET, kill: nothing to see. Paused and resumed what a paused unit covers: paused again.
                shown = {p["id"]: p for p in call(port, "GET", "/api/programs")["programs"]}
                self.assertFalse(shown[atlas]["paused"] or call(port, "GET", "/api/state")["kill"])
                self.assertEqual({n: (shown[n]["paused"], shown[n]["own_paused"], shown[n]["paused_by"]) for n in (mara, lena, otto)},
                                 dict.fromkeys((mara, lena, otto), (True, False, ["Design"])))
                entries = [json.loads(e["detail"]) for e in call(port, "GET", "/api/audit?limit=200")["entries"] if e["action"] == "team.pause"]
                if self.knows_messages:                                      # nobody has resumed Lena: only the unit was paused
                    self.assertEqual([entry.get("unit") for entry in entries], ["Design"])
                else:
                    self.assertEqual(entries[0], {"slug": "lena", "reason": "the unit is still paused"})
                # Messages: those of the deleted program have ended and keep its name, the others still wait, and
                # nothing runs before the user releases it. A version that knows messages has ended them itself, when
                # the program was deleted and when the kill switch was used, which ends everything that waits.
                if self.knows_messages:
                    ended = [("question", "Last", "Nova", "stopped"), ("question", "Mara", "Lena", "stopped"), ("note", "Mara", "Otto", "blocked")]
                else:
                    ended = [("question", "Last", "Nova", "cancelled"), *states[6:]]
                self.assertEqual(self.states(port), [*states[:5], *ended])
                self.assertEqual(after["held"], [{"program_id": nova, "reason": "stopped"}, {"program_id": lena, "reason": "stopped"}])
                self.assertEqual({e["program_id"]: e["origin_ids"] for e in after["exposure"]},
                                 {nova: [atlas], atlas: [nova], mara: [lena], lena: [mara]})
                self.assertEqual(after["activity"]["runs_last_day"], 4)
                self.assertEqual(shown[lena]["status"], "paused")

                # And it all still works: resume and release, and the message arrives; confirm, change, run.
                call(port, "POST", "/api/teams/units/%d/resume" % design)
                shown = {p["id"]: p["paused"] for p in call(port, "GET", "/api/programs")["programs"]}
                self.assertEqual([shown[n] for n in (mara, lena, otto)], [False, False, False])
                for number in (mara, lena):                                  # a simulated desktop is off after a restart
                    call(port, "POST", "/api/programs/%d/desktop" % number, {"action": "start"})
                self.assertEqual(call(port, "POST", "/api/teams/release", {})["released"], [nova, lena])
                if self.knows_messages:                                      # nothing is left to arrive: a new question, then
                    self.sends(port, mara, "Mara", ("lena", "question"))
                self.until(lambda: self.states(port)[-1] == ("reply", "Lena", "Mara", "opened"), "Mara has read the second answer")
                self.until(lambda: self.idle(port), "every program is idle")
                call(port, "POST", "/api/teams/reach", {"pairs": [{"program_ids": w["program_ids"], "fingerprint": w["fingerprint"]} for w in waits]})
                call(port, "POST", "/api/teams/changes", {"revision": call(port, "GET", "/api/teams")["revision"], "changes": [
                    {"op": "member.add", "unit_id": after["units"][0]["id"], "program_id": newcomer}]})
                self.assertTrue({(nova, iris), (nova, atlas), (nova, vault), (nova, newcomer), (newcomer, atlas)} <= self.links(port))
                run_program(port, newcomer, "new-run")
            # With that constant changed nothing is on, whatever the database says.
            with grid(REPO, self.data, SWITCHED_OFF) as port:
                self.assertEqual((call(port, "GET", "/api/teams")["enabled"], call(port, "GET", "/api/teams")["available"]), (False, False))
                run_program(port, nova, "switched-off")
            tables = self.tables(("team_programs", "team_known"))
            for rows in (tables["team_programs"], tables["team_known"]):
                self.assertEqual([row[0] for row in rows], [nova, iris, atlas, vault, mara, lena, otto, last, newcomer])
                self.assertEqual({row[1] for row in rows if row[0] == last}, {"replacement"})
        print("the previous version was %s" % self.commit)


    def test_tasks_and_the_list_of_the_user(self):
        """What programs that oversee others have set off, and what waits on the user's list. No older version
        delivers any of it. One that knows no messages leaves it all as it is, and it goes on afterwards. One that
        knows messages puts them in order by its own rules, in which a chain with nothing but an item is done:
        what it could not see is closed then, and an answer that waited in it is not delivered any more."""
        self.data = self.tmp / "managers"
        self.data.mkdir()
        late = "answered 409: .*escalation_closed"
        with check_compat.model(REPO, self.tmp / "model-3") as one:
            # 1. This version: a task that is done, an item whose answer has arrived, and everything that can wait.
            with grid(REPO, self.data) as port:
                self.provider(port, "Main", one, True)
                nova, atlas, iris, vault, last = [new_program(port, name, None) for name in ("Nova", "Atlas", "Iris", "Vault", "Last")]
                for number, name in ((nova, "Nova"), (atlas, "Atlas"), (iris, "Iris")):
                    call(port, "PUT", "/api/programs/%d/brain/IDENTITY.md" % number, {"content": self.speech(name), "mode": "always"})
                made = call(port, "POST", "/api/teams/changes", {"revision": 0, "changes": [
                    {"op": "unit.add", "name": "Coding", "manager_id": nova, "member_ids": [atlas, iris]},
                    {"op": "unit.add", "name": "Sales", "manager_id": last, "member_ids": [vault]}]})
                self.assertEqual(made["waiting"], [])
                call(port, "PUT", "/api/teams/settings", {"revision": made["revision"], "enabled": True, "accept_open_routes": True})

                def about(name: str, subject: str, **more) -> dict:
                    return {**more, "subject": subject, "text": words(name)}
                self.does(port, nova, "Nova", ("team_task", about("Nova", "Count", to="atlas")))
                done = [("task", "Nova", "Atlas", "answered"), ("reply", "Atlas", "Nova", "opened")]
                self.until(lambda: self.states(port) == done, "Nova has read the result of the task")
                self.does(port, nova, "Nova", ("team_escalate", about("Nova", "First")))
                first = call(port, "GET", "/api/teams")["escalations"][0]
                call(port, "POST", "/api/teams/escalations/%d/answer" % first["id"], {"text": ANSWERS["first"]})
                self.until(lambda: self.item(port, first)["state"] == "delivered", "Nova has got the first answer")
                self.until(lambda: self.idle(port), "every program is idle")
                self.assertIn(ANSWERS["first"], self.said_by_the_user(port, nova))
                # Iris is held, so the task for it waits, and the item that Nova writes in the same run is in a chain
                # that has something open. The next two are alone in theirs, and the fourth is from a program that
                # the older version will delete. Nova is paused when the answer to the second one comes.
                call(port, "POST", "/api/programs/%d/stop" % iris)
                self.does(port, nova, "Nova", ("team_task", about("Nova", "Weigh", to="iris")), ("team_escalate", about("Nova", "Kept")))
                self.does(port, nova, "Nova", ("team_escalate", about("Nova", "Second")), ("team_escalate", about("Nova", "Third")))
                self.does(port, last, "Last", ("team_escalate", about("Last", "Fourth")))
                call(port, "POST", "/api/programs/%d/pause" % nova)
                listed = {e["subject"]: e for e in call(port, "GET", "/api/teams")["escalations"]}
                kept, second, third, fourth = (listed[subject] for subject in ("Kept", "Second", "Third", "Fourth"))
                call(port, "POST", "/api/teams/escalations/%d/answer" % second["id"], {"text": ANSWERS["second"]})
                before = call(port, "GET", "/api/teams")
                self.assertEqual([(e["subject"], e["program_name"], e["state"], e["waits_for"]) for e in before["escalations"]], [
                    ("Kept", "Nova", "open", None), ("Second", "Nova", "answered", "program is paused"), ("Third", "Nova", "open", None),
                    ("Fourth", "Last", "open", None)])
                self.assertEqual((second["chain_id"], kept["chain_id"] != second["chain_id"]), (third["chain_id"], True))
                self.assertEqual((before["held"], self.states(port)), ([{"program_id": iris, "reason": "stopped"}], [*done, ("task", "Nova", "Iris", "waiting")]))
            stored = self.tables(MANAGER_TABLES)["team_escalations"]
            call(one, "POST", "/_mock/reset")

            # 2. The older one. Whatever it knows of messages, it cannot switch them on.
            with grid(self.old, self.data) as port:
                check_compat.enter_key_again(port, self.old)
                call(port, "DELETE", "/api/programs/%d" % last)
                self.assertEqual(new_program(port, "Replacement", None), last)
                call(port, "POST", "/api/programs/%d/resume" % nova)
                for number, word in ((nova, "old-nova"), (iris, "old-iris"), (atlas, "old-atlas"), (last, "old-replacement")):
                    run_program(port, number, word)
            with grid(self.old, self.data) as port:
                run_program(port, nova, "old-again")
            # It has not touched the list, and no model has got from it what waits there or what others wrote.
            self.assertEqual(self.tables(MANAGER_TABLES)["team_escalations"], stored)
            models = self.sent_to_models(one)
            self.assertIn(ANSWERS["first"], models["Nova"])                  # what the user told Nova is in its conversation
            for reader, text in models.items():
                self.assertNotIn(ANSWERS["second"], text)
                for writer in ("Nova", "Atlas", "Last"):
                    if writer != reader:
                        self.assertNotIn(words(writer), text, "%s got what %s has written" % (reader, writer))

            # 3. This version again.
            with grid(REPO, self.data) as port:
                after = call(port, "GET", "/api/teams")
                self.assertEqual((after["problem"], after["enabled"]), (None, True))
                # The program of the fourth item is gone and another one has its id. The item is closed, belongs
                # to nobody, and the newcomer has nothing to do with it.
                gone = self.item(port, fourth)
                self.assertEqual((gone["state"], gone["reason"], gone["program_id"], gone["program_name"]), ("closed", "deleted", None, "Last"))
                with self.assertRaisesRegex(check_compat.Failed, late):
                    call(port, "POST", "/api/teams/escalations/%d/answer" % fourth["id"], {"text": ANSWERS["third"]})
                self.assertFalse({pair for pair in self.links(port) if last in pair})
                waiting = [(e["subject"], e["state"], e["waits_for"]) for e in after["escalations"]]
                if self.knows_messages:
                    # Done for the older version, so closed for this one; and Nova is not held for an answer to them.
                    self.assertEqual(waiting, [("Kept", "open", None)])
                    for entry in (second, third):
                        now = self.item(port, entry)
                        self.assertEqual((now["state"], now["reason"], now["answer"]), ("closed", "chain", entry is second and ANSWERS["second"] or None))
                        with self.assertRaisesRegex(check_compat.Failed, late):
                            call(port, "POST", "/api/teams/escalations/%d/answer" % entry["id"], {"text": ANSWERS["third"]})
                    held = [iris]
                else:
                    # Nothing has happened to them. As after every restart, nothing starts before the user releases it.
                    self.assertEqual(waiting, [("Kept", "open", None), ("Second", "answered", "on hold"), ("Third", "open", None)])
                    held = [nova, iris]
                self.assertEqual(after["held"], [{"program_id": n, "reason": "restart" if n == nova else "stopped"} for n in held])
                self.assertEqual(self.states(port), [*done, ("task", "Nova", "Iris", "waiting")])
                self.assertNotIn(ANSWERS["second"], self.said_by_the_user(port, nova))

                # And it all still works: the task is done, and the answers reach Nova.
                for number in (nova, iris):                                  # a simulated desktop is off after a restart
                    call(port, "POST", "/api/programs/%d/desktop" % number, {"action": "start"})
                self.assertEqual(call(port, "POST", "/api/teams/release", {})["released"], held)
                self.until(lambda: self.states(port) == [*done, ("task", "Nova", "Iris", "answered"), ("reply", "Iris", "Nova", "opened")],
                           "Nova has read the result of the second task")
                call(port, "POST", "/api/teams/escalations/%d/answer" % kept["id"], {"text": ANSWERS["third"]})
                self.until(lambda: self.item(port, kept)["state"] == "delivered", "Nova has got the answer to the item that was kept")
                self.until(lambda: self.idle(port), "every program is idle")
                said = self.said_by_the_user(port, nova)
                self.assertEqual((ANSWERS["second"] in said, ANSWERS["third"] in said), (not self.knows_messages, True))
                self.assertEqual(self.item(port, second)["state"], "closed" if self.knows_messages else "delivered")
                left = [e["subject"] for e in call(port, "GET", "/api/teams")["escalations"]]
                self.assertEqual(left, [] if self.knows_messages else ["Third"])
            # With that constant changed nothing is on, whatever the database says.
            with grid(REPO, self.data, SWITCHED_OFF) as port:
                shown = call(port, "GET", "/api/teams")
                self.assertEqual((shown["enabled"], shown["available"]), (False, False))
                run_program(port, nova, "switched-off")
        print("the previous version was %s" % self.commit)


class BeforeTeamsTests(CompatCase, unittest.TestCase):
    """The last version that knows nothing of any of it."""
    commits, knows_teams = BEFORE_TEAMS, False


class BeforeMessagesTests(CompatCase, unittest.TestCase):
    """The version with units and rules, and without messages."""
    commits, knows_teams = BEFORE_MESSAGES, True


class BeforeManagersTests(CompatCase, unittest.TestCase):
    """The version with messages, in which no program gives a task and the user has no list."""
    commits, knows_teams, knows_messages = BEFORE_MANAGERS, True, True


if __name__ == "__main__":
    unittest.main()
