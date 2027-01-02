"""The library of ready-made teams (team_library.py), its index (scripts/make_templates.py) and its signature.

The tests of the signature use a small library and throwaway keys; those of the content use the real files.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import make_templates
from cybertron import brain, team_library
from cybertron_common import release
from release_support import Key, encode, needs_ssh_keygen, sign_library, write_library

REPO = Path(__file__).resolve().parent.parent


class LibraryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-library-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "library"
        self.root.mkdir()

    def open(self, signers=(), official=False) -> team_library.Library:
        return team_library.open_library(team_library.folder_reader(self.root), signers, official)

    def refused(self, library: team_library.Library, pattern: str) -> None:
        """Nothing is offered, and the user is told why."""
        self.assertRegex(library.problem or "", pattern)
        self.assertIn("Install or upgrade Cybertron again", library.problem)
        self.assertEqual(library.signature["state"], "bad")
        self.assertIsNone(library.signature["fingerprint"])
        self.assertEqual((library.teams, library.groups, library.common, library.version), ({}, [], {}, 0))
        self.assertRaises(team_library.LibraryError, library.text, "sales/lead.large.md")


@needs_ssh_keygen
class SignatureTests(LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.key = Key(self.tmp)
        write_library(self.root, self.key)

    def test_signed(self):
        for official in (False, True):
            library = self.open(self.key.signers, official)
            self.assertIsNone(library.problem)
            self.assertEqual((library.signature["state"], library.signature["fingerprint"]), ("signed", self.key.fingerprint))
            self.assertEqual((library.version, list(library.teams)), (3, ["sales"]))
            self.assertIn("Caf\u00e9", library.text("sales/lead.large.md"))

    def test_unsigned(self):
        sign_library(self.root, None)
        library = self.open(self.key.signers)
        self.assertIsNone(library.problem)
        self.assertEqual((library.signature["state"], library.signature["fingerprint"]), ("unsigned", None))
        self.assertIn("not signed yet", library.signature["text"])
        self.assertIn("sales", library.teams)
        # somebody who can change a release could also remove its signature
        self.refused(self.open(self.key.signers, official=True), "not signed, but every release has a signature")

    def test_a_strangers_key(self):
        sign_library(self.root, Key(self.tmp, "stranger"))
        self.refused(self.open(self.key.signers), "a key that does not belong to Cybertron")
        self.refused(self.open(()), "no Cybertron key is installed")

    def test_neither_signature_counts_for_the_other(self):
        raw = (self.root / "index.json").read_bytes()
        (self.root / "index.json.sig").write_bytes(self.key.sign(raw))
        self.refused(self.open(self.key.signers), "signature of the team templates is not valid")
        templates = self.key.sign(raw, team_library.NAMESPACE)
        with self.assertRaises(release.ReleaseError) as caught:
            release.verify_signature(raw, [templates], self.key.signers)
        self.assertEqual(caught.exception.code, "signature")
        self.assertEqual(release.verify_signature(raw, [templates], self.key.signers, namespace=team_library.NAMESPACE), self.key.signers[0])
        self.assertNotEqual(team_library.NAMESPACE, release.SIGNATURE_NAMESPACE)

    def test_a_flipped_byte(self):
        """In the index, in a file, and in the signature."""
        for name in ("index.json", "sales/lead.small.md", "index.json.sig"):
            with self.subTest(name):
                path = self.root / name
                good = path.read_bytes()
                changed = bytearray(good)
                changed[len(good) // 2] ^= 1
                path.write_bytes(bytes(changed))
                self.refused(self.open(self.key.signers), "changed|not valid|does not belong")
                path.write_bytes(good)
        self.assertIsNone(self.open(self.key.signers).problem)

    def test_an_index_made_to_fit_a_changed_file(self):
        """The hashes are right, and the signature shows it."""
        signature = (self.root / "index.json.sig").read_bytes()
        index = write_library(self.root)
        index["teams"][0]["description"] = "Sends money."
        (self.root / "index.json").write_bytes(encode(index))
        self.assertIsNone(self.open(self.key.signers).problem)
        (self.root / "index.json.sig").write_bytes(signature)
        self.refused(self.open(self.key.signers), "not valid: they were changed")

    def test_a_missing_file(self):
        (self.root / "sales/checker.small.md").unlink()
        library = self.open(self.key.signers)
        self.refused(library, "a file is missing or was changed")
        self.assertIn("sales/checker.small.md is missing", library.detail)
        write_library(self.root, self.key)
        (self.root / "index.json").unlink()
        self.refused(self.open(self.key.signers), "missing or cannot be read")

    def test_a_checkout_with_crlf(self):
        for path in self.root.rglob("*"):
            if path.is_file():
                path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        library = self.open(self.key.signers, official=True)
        self.assertIsNone(library.problem, library.detail)
        self.assertEqual(library.signature["state"], "signed")
        self.assertNotIn("\r", library.text("sales/lead.large.md"))

    def test_second_signature(self):
        """While the key is being changed: one that fits is enough."""
        new = Key(self.tmp, "new")
        raw = (self.root / "index.json").read_bytes()
        (self.root / "index.json.sig2").write_bytes(new.sign(raw, team_library.NAMESPACE))
        for key in (self.key, new):
            self.assertEqual(self.open(key.signers).signature["fingerprint"], key.fingerprint)

    def test_signature_that_cannot_be_used(self):
        path = self.root / "index.json.sig"
        good = path.read_bytes()
        for content in (b"", b"x", good + b"x", b"x" * 5000, good * 100):
            path.write_bytes(content)
            self.refused(self.open(self.key.signers), "not valid")
        path.unlink()
        (self.tmp / "elsewhere").write_bytes(good)
        path.symlink_to(self.tmp / "elsewhere")
        self.refused(self.open(self.key.signers), "not valid")

    def test_without_ssh_keygen(self):
        with mock.patch.object(release, "SSH_KEYGEN", str(self.tmp / "missing")):
            for official in (False, True):
                library = self.open(self.key.signers, official)
                self.assertIsNone(library.problem)
                self.assertEqual((library.signature["state"], library.signature["fingerprint"]), ("unverified", None))
                self.assertIn("cannot be checked", library.signature["text"])
            (self.root / "sales/lead.small.md").write_text("x")
            self.refused(self.open(self.key.signers), "damaged")
            sign_library(self.root, None)
            self.refused(self.open(self.key.signers, official=True), "every release has a signature")


class IndexTests(LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.index = write_library(self.root)

    def test_what_is_in_it(self):
        library = self.open()
        self.assertEqual(library.groups, [{"id": "growth", "label": "Growth"}])
        self.assertEqual(library.sha("sales/lead.large.md"), self.index["files"]["sales/lead.large.md"]["sha256"])
        for path in ("index.json", "sales/nothing.md", "../library/index.json", ""):
            self.assertRaises(team_library.LibraryError, library.text, path)
            self.assertRaises(team_library.LibraryError, library.sha, path)

    def test_files_of(self):
        library = self.open()

        def paths(*args):
            return [(item["kind"], item["path"]) for item in library.files_of(*args)]

        rest = [("team", "sales/team-rules.md"), ("common", "common/house-rules.small.md")]
        self.assertEqual(paths("sales", "small", "checker"), [("role", "sales/checker.small.md"), *rest])
        self.assertEqual(paths("sales", "small"), [("role", "sales/lead.small.md"), ("role", "sales/checker.small.md"), *rest])
        self.assertEqual(len(paths("sales", "large")), 5)
        self.assertEqual(library.files_of("sales", "large", "writer")[0],
                         {"path": "sales/writer.large.md", "kind": "role", "role": "writer", "title": "Writer"})
        for args in (("sales", "small", "writer"), ("sales", "medium"), ("nothing", "small"), ("sales", "large", "nobody")):
            self.assertRaises(team_library.LibraryError, library.files_of, *args)

    def test_strict(self):
        def change(path: str, value: object):
            """An index where the field at ``path`` is ``value``; None removes it."""
            data = copy.deepcopy(self.index)
            *way, last = [int(part) if part.isdigit() else part for part in path.split("|")]
            at = data
            for part in way:
                at = at[part]
            if value is None:
                del at[last]
            else:
                at[last] = value
            return encode(data)

        entry = self.index["files"]["sales/writer.large.md"]
        cases = [
            b"", b"[]", b"\xff", b"{}", b'{"schema": 1, "schema": 1}', b"[" * 100_000, encode(self.index)[:-1],
            change("schema", 2), change("schema", True), change("version", 0), change("version", "1"), change("extra", 1),
            change("groups", []), change("teams", {}), change("teams|0|group", "nowhere"), change("teams|0|group", []),
            change("teams|0|id", "Sales"), change("teams|0|name", ""), change("teams|0|name", "x\n"), change("teams|0|internet", 1),
            change("teams|0|sample_request", "x\x1b[0m"), change("teams|0|later", 1), change("teams|0|icon", None),
            change("teams|0|roles|0|summary", "x" * 201), change("teams|0|roles|0|title", "x" * 60), change("teams|0|roles|0|lead", False),
            change("teams|0|roles|1|lead", True), change("teams|0|roles|0|optional", True), change("teams|0|roles|0|small", ""),
            change("teams|0|roles|2|checker", False), change("teams|0|roles|1|id", "lead"), change("teams|0|roles|1|large", 5),
            # a path that is not in the list, one of another folder, and one that nobody uses
            change("teams|0|roles|1|large", "sales/other.large.md"), change("teams|0|roles|1|large", "../secret.md"),
            change("teams|0|roles|1|large", "common/house-rules.md"), change("common|large", "sales/team-rules.md"),
            change("files|sales/unused.md", entry), change("files|sales/writer.large.md", None),
            change("files|../x.md", entry), change("files|/etc/x.md", entry), change("files|sales/../x.md", entry),
            change("files|sales/x.txt", entry), change("files|sales/writer.large.md|size", entry["size"] + 1),
            change("files|sales/writer.large.md|size", 70_000), change("files|sales/writer.large.md|sha256", "0" * 64),
            change("files|sales/writer.large.md|sha256", entry["sha256"].upper()), b" " * (team_library.MAX_INDEX + 1),
        ]
        for number, raw in enumerate(cases):
            with self.subTest(number, start=raw[:60]):
                (self.root / "index.json").write_bytes(raw)
                self.refused(self.open(), "damaged")
        (self.root / "index.json").write_bytes(encode(self.index))
        self.assertIsNone(self.open().problem)

    def test_somebody_checks_in_every_version(self):
        self.index["teams"][0]["roles"][2].update(small=None)
        del self.index["files"]["sales/checker.small.md"]
        (self.root / "index.json").write_bytes(encode(self.index))
        self.assertIn("nobody checks the work of sales (small)", self.open().detail)
        self.index["teams"][0]["roles"][0].update(checks_in_small=True)
        (self.root / "index.json").write_bytes(encode(self.index))
        self.assertIsNone(self.open().problem)

    def test_links_and_pipes(self):
        path, other = self.root / "sales/writer.large.md", self.tmp / "same"
        other.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(other)
        self.refused(self.open(), "damaged")
        path.unlink()
        os.mkfifo(path)
        self.refused(self.open(), "damaged")
        path.unlink()
        path.write_bytes(other.read_bytes())
        self.assertIsNone(self.open().problem)
        (self.root / "sales").rename(self.tmp / "sales")
        (self.root / "sales").symlink_to(self.tmp / "sales")
        self.refused(self.open(), "damaged")

    def test_not_utf8(self):
        content = b"caf\xe9\n"
        (self.root / "sales/writer.large.md").write_bytes(content)
        self.index["files"]["sales/writer.large.md"] = {"sha256": team_library.hashlib.sha256(content).hexdigest(), "size": len(content)}
        (self.root / "index.json").write_bytes(encode(self.index))
        self.refused(self.open(), "damaged")

    def test_names_of_programs(self):
        for short, title, name in (("Software", "QA Tester", "Software QA Tester"), ("Sales", "Sales Lead", "Sales Lead"),
                                   ("Vendors", "Vendor Researcher", "Vendor Researcher"), ("Data", "Data Cleaner", "Data Cleaner"),
                                   ("Research", "Report Writer", "Research Report Writer")):
            self.assertEqual(team_library.program_name({"short": short}, {"title": title}), name)


class LoadTests(LibraryTestCase):
    def setUp(self):
        super().setUp()
        write_library(self.root)
        patched = mock.patch.dict(team_library._loaded, clear=True)
        patched.start()
        self.addCleanup(patched.stop)

    def test_read_once(self):
        first = team_library.load(self.root, (), False)
        (self.root / "sales/lead.large.md").write_text("changed while the server runs")
        self.assertIs(team_library.load(self.root, (), False), first)
        self.assertIn("Caf\u00e9", first.text("sales/lead.large.md"))
        # asked differently: another answer
        self.assertIsNotNone(team_library.load(self.root, (), True).problem)

    def test_a_problem_can_pass(self):
        path = self.root / "sales/lead.large.md"
        good = path.read_bytes()
        path.unlink()
        with mock.patch.object(team_library.time, "monotonic", return_value=1000.0) as clock:
            self.assertIsNotNone(team_library.load(self.root, (), False).problem)
            path.write_bytes(good)
            self.assertIsNotNone(team_library.load(self.root, (), False).problem)
            clock.return_value += team_library.RETRY_SECONDS
            self.assertIsNone(team_library.load(self.root, (), False).problem)

    def test_installed_from_a_release(self):
        record = self.tmp / "VERSION.json"
        self.assertFalse(team_library.installed_from_release(self.tmp))
        for text, official in (('{"version": "0.2.0", "released_at": "2027-01-01T00:00:00Z"}', True),
                               ('{"version": "0.2.0", "released_at": null}', False), ('{"version": "0.2.0"}', False), ("[]", False),
                               ("damaged", False)):
            record.write_text(text)
            self.assertEqual(team_library.installed_from_release(self.tmp), official, text)

    def test_keys_of_this_code(self):
        self.assertEqual(team_library.installed_signers(), release.parse_signers((REPO / release.SIGNERS_FILE).read_bytes()))
        self.assertEqual(team_library.installed_signers(self.tmp), ())
        (self.tmp / "vm").mkdir()
        (self.tmp / release.SIGNERS_FILE).write_text("damaged")
        self.assertEqual(team_library.installed_signers(self.tmp), ())


class MakeTemplatesTests(LibraryTestCase):
    """The script, on a copy of the real files."""

    def setUp(self):
        super().setUp()
        self.root.rmdir()
        shutil.copytree(team_library.FOLDER, self.root)

    def test_write_and_check(self):
        raw = (self.root / "index.json").read_bytes()
        self.assertEqual(make_templates.write(self.root), "The index is up to date.")
        make_templates.check(self.root)
        self.assertEqual(make_templates.render(self.root), raw)
        (self.root / "sales/checker.large.md").write_text("Something else.\n")
        with self.assertRaisesRegex(make_templates.Stop, "does not match"):
            make_templates.check(self.root)
        (self.root / "index.json.sig").write_bytes(b"of the old index")
        self.assertIn("Removed, because it was for the old index: index.json.sig", make_templates.write(self.root))
        self.assertFalse((self.root / "index.json.sig").exists())
        make_templates.check(self.root)

    def test_every_file_is_used_and_exists(self):
        (self.root / "sales/new-role.large.md").write_text("x")
        with self.assertRaisesRegex(make_templates.Stop, "used by no team: sales/new-role.large.md"):
            make_templates.render(self.root)
        (self.root / "sales/new-role.large.md").unlink()
        (self.root / "sales/checker.large.md").unlink()
        with self.assertRaisesRegex(make_templates.Stop, "missing in the folder: sales/checker.large.md"):
            make_templates.render(self.root)

    def test_research_notes_stop_the_index(self):
        (self.root / "sales/sources.md").write_text("Internal notes.\n")
        with self.assertRaisesRegex(make_templates.Stop, "used by no team: sales/sources.md"):
            make_templates.write(self.root)

    @needs_ssh_keygen
    def test_verify(self):
        key = Key(self.tmp)
        sign_library(self.root, None)
        with self.assertRaisesRegex(make_templates.Stop, "not signed"):
            make_templates.verify(self.root, key.signers)
        sign_library(self.root, key)
        self.assertEqual(make_templates.verify(self.root, key.signers), key.fingerprint)

    def test_command(self):
        def run(*arguments):
            out, errors = io.StringIO(), io.StringIO()
            with mock.patch.object(team_library, "FOLDER", self.root), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(errors):
                return make_templates.main(list(arguments)), out.getvalue() + errors.getvalue()

        self.assertEqual(run("--check"), (0, "The index matches the files.\n"))
        (self.root / "catalog.md").unlink()
        status, said = run("--check")
        self.assertEqual((status, said), (1, "Stopped: missing in the folder: catalog.md\n"))


class ContentTests(unittest.TestCase):
    """The library that is shipped."""

    @classmethod
    def setUpClass(cls):
        cls.library = team_library.open_library(team_library.folder_reader(team_library.FOLDER), team_library.installed_signers(), False)

    def setUp(self):
        self.assertIsNone(self.library.problem, self.library.detail)

    def test_the_index_matches_the_files(self):
        make_templates.check(team_library.FOLDER)

    def test_no_research_notes_are_shipped(self):
        """Each team's sources.md is an internal note of the people who wrote the library. None of them is for users."""
        found = [path for path in team_library.FOLDER.rglob("*") if "sources" in path.name.lower()]
        self.assertEqual(found, [])
        self.assertNotIn("sources.md", (team_library.FOLDER / "index.json").read_text())
        for team in self.library.teams.values():
            self.assertNotIn("sources", team)
            for variant in team_library.VARIANTS:
                files = self.library.files_of(team["id"], variant)
                self.assertEqual({file["kind"] for file in files}, {"role", "team", "common"})
            self.assertRaises(team_library.LibraryError, self.library.text, team["id"] + "/sources.md")

    def test_groups_and_teams(self):
        """Approved by the user, in this order."""
        groups = {group["label"]: [team["name"] for team in self.library.teams.values() if team["group"] == group["id"]]
                  for group in self.library.groups}
        self.assertEqual(groups, {
            "Product & Engineering": ["Software Engineering", "Data & Analytics", "Research & Insights"],
            "Growth & Customers": ["Marketing", "Content Studio", "Sales", "Customer Support"],
            "Business Operations": ["Finance & Accounting", "Legal & Compliance", "People & HR", "Operations & Projects",
                                    "Procurement & Vendors", "Executive Office"],
            "IT & Infrastructure": ["Platform & DevOps", "Microsoft Infrastructure"],
        })

    def test_the_same_as_the_catalog(self):
        catalog = self.library.text("catalog.md")
        found = re.findall(r"^### (.+) \(`([a-z-]+)/`\)\n(.+)\n- Large: (.+)\n- Small: (.+)$", catalog, re.M)
        self.assertEqual([(name, id, text) for name, id, text, _, _ in found],
                         [(team["name"], team["id"], team["description"]) for team in self.library.teams.values()])
        for _, id, _, large, small in found:
            roles = self.library.teams[id]["roles"]
            self.assertEqual(large.count(",") + 1, len(roles), id)
            self.assertEqual(small.count("*"), len([role for role in roles if role["small"]]), id)

    def test_switches(self):
        def teams(flag):
            return {id for id, team in self.library.teams.items() if team[flag]}

        def roles(flag):
            return {role["id"] for team in self.library.teams.values() for role in team["roles"] if role[flag]}

        self.assertEqual(teams("internet"), {"research-insights", "marketing", "content-studio", "sales", "procurement-vendors",
                                             "legal-compliance"})
        self.assertEqual(teams("code_tab"), {"software-engineering"})
        self.assertEqual(roles("vision"), {"ux-designer", "designer", "brand-claims-checker", "video-and-photo-editor", "checker"})
        self.assertEqual([t["id"] for t in self.library.teams.values() for r in t["roles"] if r["id"] == "checker" and r["vision"]], ["content-studio"])
        self.assertEqual(roles("optional"), {"messaging-engineer"})
        self.assertEqual(roles("checks_in_small"), {"chief-of-staff"})

    def test_names_of_programs(self):
        names = [team_library.program_name(team, role) for team in self.library.teams.values() for role in team["roles"]]
        self.assertEqual(len(set(names)), len(names))
        for name in names:
            words = [word.lower().rstrip("s") for word in name.split()]
            self.assertEqual(len(set(words)), len(words), name)
            self.assertLessEqual(len(name), 60)

    def test_what_a_program_gets_fits_in_its_brain(self):
        for id, team in self.library.teams.items():
            for role in team["roles"]:
                for variant in team_library.VARIANTS:
                    if role[variant]:
                        files = self.library.files_of(id, variant, role["id"])
                        size = sum(len(self.library.text(item["path"])) for item in files)
                        self.assertLess(size, brain.BUDGET_CHARS * 2 // 3, files[0]["path"])     # room for its own notes
                        self.assertEqual(len({item["path"].rpartition("/")[2] for item in files[:2]}), 2)

    def test_texts(self):
        for id, team in self.library.teams.items():
            self.assertIn("made-up request for a test drive", team["sample_request"], id)
            for role in team["roles"]:
                self.assertRegex(role["summary"], r"\A[A-Z].*\.\Z")
                self.assertNotRegex(role["summary"], r"(?i)\b(agent|bot)\b")

    def test_icons_exist(self):
        source = (REPO / "web" / "js" / "dom.js").read_text(encoding="utf-8")
        icons = set(re.findall(r"^  (\w+): \['M", source, re.M))
        self.assertEqual({team["icon"] for team in self.library.teams.values()} - icons, set())

    def test_line_ends_in_a_checkout(self):
        self.assertIn("server/cybertron/team_library_files/** text eol=lf", (REPO / ".gitattributes").read_text().splitlines())


if __name__ == "__main__":
    unittest.main()
