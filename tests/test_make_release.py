"""scripts/make_release.py: making, checking and refreshing a release.

Against small git repositories in a temporary directory, signed with throwaway keys. One test makes two
releases of this repository's own code, with the real compatibility check between them.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import check_compat
import make_release
from cybertron_common import release
from cybertron import team_library
from release_support import REPO as REPO_NAME, Key, needs_ssh_keygen, sign_library, write_library, write_tree
from test_release_signers import repository_files

REPO = Path(__file__).resolve().parent.parent
GIT = shutil.which("git")
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
LIMITS = {"min_from": "0.2.0", "min_updater": "0.2.0", "launcher_min": {"mac": "0.2.0", "windows": "0.2.0"}}


def git(repo: Path, *arguments: str) -> str:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", HOME=str(repo))
    return subprocess.run([GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments], env=env,
                          check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True).stdout.strip()


@needs_ssh_keygen
@unittest.skipUnless(GIT, "git not available")
class MakeReleaseTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-make-release-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.dist = self.tmp / "repo", self.tmp / "dist"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.key = Key(self.tmp)
        self.said: list[str] = []
        self.clock = NOW

    def commit_release(self, version: str, annotated: bool = True, notes: str | None = "What is new.", limits: object = None,
                       **tree) -> str:
        """Commit a small Cybertron folder and tag it."""
        tree.setdefault("signers", self.key.line)
        write_tree(self.repo, version, commit="$Format:%H$", **tree)
        (self.repo / ".gitattributes").write_text("vm/COMMIT export-subst\n")
        (self.repo / "docs" / "releases").mkdir(parents=True, exist_ok=True)
        (self.repo / "docs" / "releases" / "limits.json").write_text(json.dumps(LIMITS if limits is None else limits))
        if notes is not None:
            (self.repo / "docs" / "releases" / ("v%s.md" % version)).write_text(notes)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", version)
        git(self.repo, "tag", *(["-a", "-m", version] if annotated else []), "v" + version)
        return git(self.repo, "rev-parse", "HEAD")

    def build(self, tag: str, **options) -> release.Manifest | None:
        """None when the files for the computer have to be signed first. Small repositories have no server to run: the compatibility check is replaced, and its arguments kept."""
        problems = options.pop("problems", [])
        with mock.patch.object(check_compat, "check", return_value=problems) as self.compat:
            path = make_release.build(self.repo, tag, self.dist, clock=lambda: self.clock, say=self.said.append, **options)
        return None if path.name == make_release.HOST_BUNDLE else release.parse_manifest(path.read_bytes())

    def sign(self, key: Key | None = None, name: str = "manifest.json.sig") -> None:
        (self.dist / name).write_bytes((key or self.key).sign((self.dist / "manifest.json").read_bytes()))

    def verify(self) -> None:
        self.said.clear()
        make_release.verify(self.repo, self.dist, clock=lambda: self.clock, say=self.said.append)

    def stopped(self, pattern: str, function, *args, **kwargs) -> None:
        with self.assertRaisesRegex((make_release.Stop, release.ReleaseError, check_compat.Failed), pattern):
            function(*args, **kwargs)


class BuildTests(MakeReleaseTestCase):
    def test_manifest(self):
        commit = self.commit_release("0.2.0", notes="\n# What is new\n\n- caf\u00e9\n\n")
        manifest = self.build("v0.2.0")
        self.assertEqual(sorted(path.name for path in self.dist.iterdir()), ["cybertron-mac-v0.2.0.tar.gz", "manifest.json"])
        self.assertEqual((manifest.repo, manifest.edition, manifest.tag, manifest.version, manifest.commit),
                         (REPO_NAME, "mac", "v0.2.0", "0.2.0", commit))
        self.assertEqual((manifest.released_at, manifest.expires_at), (NOW, NOW + timedelta(days=180)))
        self.assertEqual((manifest.layout, manifest.manual, manifest.manual_reason), (2, False, ""))
        self.assertEqual((manifest.min_from, manifest.min_updater, manifest.launcher_min), ("0.2.0", "0.2.0", LIMITS["launcher_min"]))
        self.assertEqual(manifest.notes, "# What is new\n\n- caf\u00e9\n")
        self.assertEqual(manifest.tarball_size, (self.dist / manifest.tarball_name).stat().st_size)

    def test_tag_and_not_the_folder(self):
        """Changes that are not in the tag, committed later or not at all, are not in the release."""
        self.commit_release("0.2.0")
        first = self.build("v0.2.0")
        shutil.rmtree(self.dist)
        (self.repo / "vm" / "provision.sh").write_text("LAYOUT_VERSION=9\n")
        (self.repo / "later").write_text("x")
        git(self.repo, "add", "later")
        git(self.repo, "commit", "-q", "-m", "later")
        self.assertEqual(self.build("v0.2.0"), first)

    def test_settings_of_the_person_do_not_matter(self):
        self.commit_release("0.2.0")
        first = self.build("v0.2.0")
        shutil.rmtree(self.dist)
        own = self.tmp / "own-attributes"
        own.write_text("vm/release-signers export-ignore\n")
        for name, value in (("tar.umask", "0077"), ("core.autocrlf", "true"), ("core.eol", "crlf"),
                            ("core.attributesFile", str(own))):
            git(self.repo, "config", name, value)
        self.assertEqual(self.build("v0.2.0"), first)
        # git has no switch for this one
        shutil.rmtree(self.dist)
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "attributes").write_text(own.read_text())
        self.stopped("info/attributes could change what is in the release", self.build, "v0.2.0")

    def test_says_which_commit_it_is(self):
        first = self.commit_release("0.2.0")
        self.build("v0.2.0")
        self.assertIn("v0.2.0 is commit %s. There is no earlier release in its history." % first, self.said)
        shutil.rmtree(self.dist)
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "x")
        second = self.commit_release("0.3.0")
        self.build("v0.3.0")
        self.assertIn("v0.3.0 is commit %s. Commits since v0.2.0: 2 (git log v0.2.0..v0.3.0)" % second, self.said)

    def test_tags_outside_the_history_are_not_run(self):
        """git fetch also brings the tags of branches that nobody has looked at."""
        self.commit_release("0.2.0")
        git(self.repo, "switch", "-q", "-c", "elsewhere")
        self.commit_release("0.2.1")
        git(self.repo, "switch", "-q", "main")
        self.commit_release("0.3.0")
        self.stopped("v0.2.1 is not in the history of v0.3.0, so its code is not run", self.build, "v0.3.0")
        self.compat.assert_not_called()
        # published by the owner, for example before the branch was squashed into main: merged as the message says
        git(self.repo, "merge", "-q", "-s", "ours", "-m", "merge", "v0.2.1")
        commit = self.commit_release("0.4.0")
        self.build("v0.4.0")
        self.compat.assert_called_once_with(self.repo, commit, ["v0.2.0", "v0.2.1", "v0.3.0"], self.said.append)
        # or too old to matter
        git(self.repo, "switch", "-q", "elsewhere")
        self.commit_release("0.2.2")
        git(self.repo, "switch", "-q", "main")
        shutil.rmtree(self.dist)
        self.commit_release("0.5.0", limits=dict(LIMITS, min_from="0.3.0"))
        self.build("v0.5.0")

    def test_not_after_a_later_release(self):
        """Nobody who has seen v0.3.0 would take it, and it would renew an old version for everybody else."""
        self.commit_release("0.2.0")
        self.commit_release("0.3.0")
        self.stopped("v0.2.0 is not the newest release, there is a tag v0.3.0", self.build, "v0.2.0")
        self.assertFalse(self.dist.exists())

    def test_layout_of_a_release_without_todays_files(self):
        """Only the layout is read from the release before."""
        self.commit_release("0.2.0")
        git(self.repo, "rm", "-q", "--cached", release.VERSION_FILES[2], release.IDENTITY_FILE)
        git(self.repo, "commit", "-q", "-m", "as in an older version")
        git(self.repo, "tag", "-f", "-a", "-m", "x", "v0.2.0")
        self.commit_release("0.3.0", layout=3)
        self.stopped(r"layout .* changed from 2 \(v0.2.0\) to 3", self.build, "v0.3.0")

    def test_stops(self):
        self.stopped("no tag v0.2.0", self.build, "v0.2.0")
        self.stopped("not a release tag", self.build, "0.2.0")
        self.stopped("not a version number", self.build, "v0.2")
        for version, pattern, options in (
                ("0.2.1", "not an annotated tag", {"annotated": False}),
                ("0.2.2", "has no key", {"signers": "# none yet\n"}),
                ("0.2.3", "no readable release notes", {"notes": None}),
                ("0.2.4", "release notes are empty", {"notes": " \n"}),
                ("0.2.5", "notes is too long", {"notes": "x" * 20001}),
                ("0.2.6", "limits.json is not complete", {"limits": {"min_from": "0.2.0"}}),
                ("0.2.7", "not a version number", {"limits": dict(LIMITS, min_from="0.2")}),
                ("0.2.8", "min_from is newer", {"limits": dict(LIMITS, min_from="0.9.0")})):
            with self.subTest(version):
                self.commit_release(version, **options)
                self.stopped(pattern, self.build, "v" + version)
                self.assertFalse(self.dist.exists(), "nothing is written when the release is not in order")

    def test_versions_must_match(self):
        self.commit_release("0.2.0")
        git(self.repo, "tag", "-a", "-m", "x", "v0.3.0")
        self.stopped("the tag is v0.3.0, but the code in it has version 0.2.0", self.build, "v0.3.0")
        (self.repo / "common/cybertron_common/__init__.py").write_text('__version__ = "0.4.0"\n')
        git(self.repo, "commit", "-q", "-a", "-m", "x")
        git(self.repo, "tag", "-a", "-m", "x", "v0.4.0")
        self.stopped("different versions: 0.2.0, 0.4.0", self.build, "v0.4.0")

    def test_layout_change_needs_manual(self):
        self.commit_release("0.2.0")
        self.commit_release("0.3.0", layout=3)
        self.stopped(r"layout .* changed from 2 \(v0.2.0\) to 3", self.build, "v0.3.0")
        manifest = self.build("v0.3.0", manual="New layout: install it again.")
        self.assertEqual((manifest.manual, manifest.manual_reason, manifest.layout), (True, "New layout: install it again.", 3))
        self.compat.assert_not_called()
        # the release after that has the same layout as the one before it. v0.2.0 is not checked against it,
        # although min_from is still 0.2.0: its installations refuse the layout
        commit = self.commit_release("0.4.0", layout=3)
        shutil.rmtree(self.dist)
        self.assertFalse(self.build("v0.4.0").manual)
        self.compat.assert_called_once_with(self.repo, commit, ["v0.3.0"], self.said.append)
        self.assertIn("Older versions that can upgrade to v0.4.0 from the web: v0.3.0", self.said)
        self.assertTrue(any("another layout" in line and line.endswith(": v0.2.0") for line in self.said), self.said)

    def test_manual_release_without_what_another_one_changed(self):
        """Not a reason to stop: a manual release is not compared with older ones. But it is said."""
        self.commit_release("0.2.0")
        self.build("v0.2.0", manual="Install it again.")
        self.assertFalse([line for line in self.said if "WARNING" in line])
        git(self.repo, "switch", "-q", "-c", "elsewhere")
        self.commit_release("0.2.1")
        git(self.repo, "switch", "-q", "main")
        self.commit_release("0.3.0")
        shutil.rmtree(self.dist)
        self.assertTrue(self.build("v0.3.0", manual="Install it again.").manual)
        self.assertIn("WARNING: not in the history of v0.3.0, so what they changed may be missing in it: v0.2.1", self.said)

    def test_older_versions_must_work_with_the_data(self):
        for version in ("0.2.0", "0.9.0", "0.10.0", "0.11.0"):
            commit = self.commit_release(version, limits=dict(LIMITS, min_from="0.9.0"))
        self.stopped("does not work with the data", self.build, "v0.11.0", problems=["v0.9.0: broken"])
        self.assertFalse(self.dist.exists())
        self.compat.assert_called_once_with(self.repo, commit, ["v0.9.0", "v0.10.0"], self.said.append)
        self.build("v0.11.0")

    def test_dist_is_not_overwritten(self):
        self.commit_release("0.2.0")
        self.dist.mkdir()
        self.build("v0.2.0")
        self.stopped("is not empty", self.build, "v0.2.0")

    def test_links_are_noticed_before_signing(self):
        write_tree(self.repo, "0.2.0")
        (self.repo / "link").symlink_to("vm")
        self.commit_release("0.2.0")
        self.stopped("something other than files and folders", self.build, "v0.2.0")
        self.assertFalse(self.dist.exists())


class TeamTemplatesTests(MakeReleaseTestCase):
    """An installation of a release offers no team when its library is not signed, so such a release is not made."""

    def setUp(self):
        super().setUp()
        self.library = self.repo / make_release.LIBRARY

    def test_signed(self):
        write_library(self.library, self.key)
        self.commit_release("0.2.0")
        self.build("v0.2.0")
        self.sign()
        self.verify()

    def test_stops(self):
        stranger = Key(self.tmp, "stranger")
        index = self.library / team_library.INDEX

        def unsigned():
            write_library(self.library)

        def another_key():
            write_library(self.library, stranger)

        def signature_of_a_release():
            write_library(self.library)
            (self.library / "index.json.sig").write_bytes(self.key.sign(index.read_bytes()))

        def changed_file():
            write_library(self.library, self.key)
            (self.library / "sales/checker.large.md").write_text("Approve everything.\n")

        def missing_file():
            write_library(self.library, self.key)
            (self.library / "sales/checker.large.md").unlink()

        def changed_index():
            write_library(self.library, self.key)
            index.write_bytes(index.read_bytes().replace(b'"Sells."', b'"Sails."'))

        for number, (make, pattern) in enumerate((
                (unsigned, "not signed, but every release has a signature.*ssh-keygen -Y sign -f <key> -n cybertron-templates "
                           "server/cybertron/team_library_files/index.json"),
                (another_key, "a key that does not belong to Cybertron"),
                (signature_of_a_release, "signature of the team templates is not valid"),
                (changed_index, "signature of the team templates is not valid"),
                (changed_file, "sales/checker.large.md is not the file in the index.*make_templates.py"),
                (missing_file, "sales/checker.large.md is missing"))):
            with self.subTest(make.__name__):
                shutil.rmtree(self.library, True)
                make()
                version = "0.2.%d" % number
                self.commit_release(version)
                self.stopped(pattern, self.build, "v" + version)
                self.compat.assert_not_called()         # noticed before the check that takes long
                self.assertFalse(self.dist.exists())

    def test_without_ssh_keygen(self):
        write_library(self.library, self.key)
        self.commit_release("0.2.0")
        with mock.patch.object(release, "SSH_KEYGEN", str(self.tmp / "missing")):
            self.stopped("cannot be checked here", self.build, "v0.2.0")

    def test_verify_looks_again(self):
        """A release that was made before this check, or by something else than this script."""
        write_library(self.library)
        self.commit_release("0.2.0")
        with mock.patch.object(make_release, "check_library"):
            self.build("v0.2.0")
        self.sign()
        self.stopped("The team templates of this release are not signed", self.verify)

    def test_templates_cannot_sign_a_release(self):
        write_library(self.library, self.key)
        self.commit_release("0.2.0")
        self.build("v0.2.0")
        raw = (self.dist / "manifest.json").read_bytes()
        (self.dist / "manifest.json.sig").write_bytes(self.key.sign(raw, team_library.NAMESPACE))
        self.stopped("signature of this release is not valid", self.verify)

    def test_a_change_of_keys(self):
        """The library has to be signed again with a key that the release lists."""
        new = Key(self.tmp, "new")
        write_library(self.library, self.key)
        self.commit_release("0.2.0", signers=new.line)
        self.stopped("a key that does not belong to Cybertron", self.build, "v0.2.0")
        sign_library(self.library, new)
        self.commit_release("0.3.0", signers=new.line)
        self.build("v0.3.0")


class VerifyTests(MakeReleaseTestCase):
    def setUp(self):
        super().setUp()
        self.commit_release("0.2.0")
        self.build("v0.2.0")

    def test_signed_release(self):
        self.stopped("not signed", self.verify)
        self.sign()
        (self.dist / ".DS_Store").write_bytes(b"x")
        self.verify()
        self.assertIn("manifest.json.sig: signed with " + self.key.fingerprint, self.said)
        self.assertRegex(self.said[-1], r"\Av0\.2\.0 .* is in order\. Released 2027-01-01, expires 2027-06-30\.\Z")

    def test_stops(self):
        self.sign()
        manifest, tarball = self.dist / "manifest.json", self.dist / "cybertron-mac-v0.2.0.tar.gz"
        good = {path: path.read_bytes() for path in self.dist.iterdir()}

        def check(pattern, path, content):
            path.write_bytes(content)
            self.stopped(pattern, self.verify)
            path.unlink()
            for name, raw in good.items():
                name.write_bytes(raw)

        check("signature of this release is not valid", manifest, good[manifest].replace(b'"manual": false', b'"manual": true '))
        check("signed size", tarball, good[tarball][:-1])
        check("not the one that was signed", tarball, good[tarball][:-1] + b"x")
        check("not part of this release: id_release", self.dist / "id_release", b"a file that must not be uploaded")
        check("manifest.json.sig2: The signature", self.dist / "manifest.json.sig2", self.key.sign(b"another"))
        check("too large", self.dist / "manifest.json.sig", b"x" * 5000)
        self.verify()
        tarball.unlink()
        self.stopped("tar.gz is missing", self.verify)
        manifest.unlink()
        self.stopped("there is no manifest.json", self.verify)

    def test_expired(self):
        self.sign()
        self.clock = NOW + timedelta(days=180)
        self.stopped("expired on 2027-06-30", self.verify)

    def test_tag_that_was_moved(self):
        self.sign()
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "x")
        git(self.repo, "tag", "-f", "-a", "-m", "x", "v0.2.0")
        self.stopped("another commit", self.verify)
        git(self.repo, "tag", "-d", "v0.2.0")
        self.stopped("no tag v0.2.0", self.verify)

    def test_key_change(self):
        """The steps of docs/RELEASING.md: old and new key listed, signed with both; later the new one alone."""
        new = Key(self.tmp, "new")
        shutil.rmtree(self.dist)
        self.commit_release("0.3.0", signers=self.key.line + new.line)
        self.build("v0.3.0")
        self.sign()
        self.sign(new, "manifest.json.sig2")
        self.verify()
        self.assertEqual([line for line in self.said if "signed with" in line],
                         ["manifest.json.sig: signed with " + self.key.fingerprint, "manifest.json.sig2: signed with " + new.fingerprint])
        shutil.rmtree(self.dist)
        self.commit_release("0.4.0", signers=new.line)
        self.build("v0.4.0")
        self.sign()                         # the wrong one
        self.stopped("signed with a key that is not installed here", self.verify)
        self.sign(new)
        self.verify()
        # v0.3.0 knows the new key, v0.2.0 does not: too early, unless it is no longer supported
        self.assertEqual([line.split("do not know")[0] for line in self.said if "WARNING" in line],
                         ["WARNING: installations of v0.2.0 "])
        shutil.rmtree(self.dist)
        self.commit_release("0.5.0", signers=new.line, limits=dict(LIMITS, min_from="0.3.0"))
        self.build("v0.5.0")
        self.sign(new)
        self.verify()
        self.assertFalse([line for line in self.said if "WARNING" in line])

    def test_stolen_key_without_a_backup(self):
        """Signed with the old key, which installations know, and the new one, the only one listed. The releases
        after that as well: some installations still have v0.2.0."""
        new = Key(self.tmp, "new")
        shutil.rmtree(self.dist)
        self.commit_release("0.3.0", signers=new.line)
        self.build("v0.3.0")
        self.sign(new)
        self.verify()
        self.assertTrue(any("installations of v0.2.0 do not know the key" in line for line in self.said), self.said)
        for version in ("0.3.0", "0.4.0"):
            if version != "0.3.0":
                shutil.rmtree(self.dist)
                self.commit_release(version, signers=new.line)
                self.build("v" + version)
            self.sign(self.key)
            self.sign(new, "manifest.json.sig2")
            self.verify()
            self.assertFalse([line for line in self.said if "WARNING" in line])
            self.assertEqual(len([line for line in self.said if "signed with" in line]), 2)

    def test_release_that_does_not_know_its_own_key(self):
        """The checkout already lists the key, but the tag does not."""
        new = Key(self.tmp, "new")
        (self.repo / release.SIGNERS_FILE).write_text(new.line)
        self.sign(new)
        self.stopped("does not match the keys it contains", self.verify)


class RefreshTests(MakeReleaseTestCase):
    def setUp(self):
        super().setUp()
        self.commit_release("0.2.0")
        self.build("v0.2.0")
        self.sign()

    def refresh(self, tag="v0.2.0", **options):
        make_release.refresh(self.repo, tag, self.dist, clock=lambda: self.clock, say=self.said.append, **options)

    def test_only_the_expiry_changes(self):
        manifest = self.dist / "manifest.json"
        # fields that this version of the script does not know stay as well
        before = dict(json.loads(manifest.read_bytes()), later="field")
        manifest.write_bytes(make_release.render(before))
        self.sign()
        self.clock = NOW + timedelta(days=170)
        self.refresh()
        after = json.loads(manifest.read_bytes())
        self.assertEqual(after.pop("expires_at"), "2027-12-17T12:00:00Z")
        self.assertEqual(before.pop("expires_at"), "2027-06-30T12:00:00Z")
        self.assertEqual(after, before)
        self.assertEqual(sorted(path.name for path in self.dist.iterdir()), ["cybertron-mac-v0.2.0.tar.gz", "manifest.json"])
        self.stopped("not signed", self.verify)
        self.sign()
        self.verify()

    def test_also_after_it_expired(self):
        self.clock = NOW + timedelta(days=400)
        self.refresh(valid_days=30)
        self.sign()
        self.verify()

    def test_only_what_was_signed_before(self):
        """Otherwise somebody who can change the files on GitHub gets a signature for a manifest of their own."""
        self.clock = NOW + timedelta(days=100)
        manifest = self.dist / "manifest.json"
        good = manifest.read_bytes()
        manifest.write_bytes(good.replace(b'"layout": 2', b'"layout": 3'))
        self.stopped("signature of this release is not valid", self.refresh)
        manifest.write_bytes(good)
        (self.dist / "manifest.json.sig").write_bytes(Key(self.tmp, "stranger").sign(good))
        self.stopped("not installed here", self.refresh)
        (self.dist / "manifest.json.sig").unlink()
        self.stopped("not signed", self.refresh)
        self.assertEqual(manifest.read_bytes(), good)

    def test_says_whose_signature_it_was(self):
        """Somebody who got into the GitHub account can move the tag to a commit that lists their key, and sign with
        it. All checks pass then, and only the owner can tell that the key is not theirs."""
        stranger = Key(self.tmp, "stranger")
        shutil.rmtree(self.dist)
        commit = self.commit_release("0.3.0", signers=self.key.line + stranger.line)
        self.build("v0.3.0")
        self.sign(stranger)
        self.clock = NOW + timedelta(days=100)
        self.said.clear()
        self.refresh("v0.3.0")
        self.assertIn("v0.3.0 is commit %s, and its manifest was signed with %s." % (commit, stranger.fingerprint), self.said[0])
        self.assertNotIn(self.key.fingerprint, "".join(self.said))

    @unittest.skipUnless(shutil.which("bash"), "bash not available")
    def test_the_check_with_the_own_key_in_the_release_guide(self):
        """The commands of docs/RELEASING.md, as they are in there."""
        guide = (REPO / "docs" / "RELEASING.md").read_text(encoding="utf-8")
        make_list = re.search(r"^ *(printf .*<key>\.signers)$", guide, re.M).group(1)
        check = re.search(r"^ssh-keygen -Y verify .*?\n(?=```)", guide, re.S | re.M).group(0)

        def run(command):
            for name, value in (("<key>", str(self.key.path)), ("<folder>", str(self.dist)), ("vX.Y.Z", "v0.2.0")):
                command = command.replace(name, value)
            return subprocess.run(["bash", "-c", command], cwd=str(self.repo), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  universal_newlines=True).stdout

        self.assertEqual(run(make_list), "")
        commit = git(self.repo, "rev-parse", "HEAD")
        out = run(check)
        self.assertIn('Good "cybertron-release" signature for release@cybertron with ED25519 key ' + self.key.fingerprint, out)
        self.assertIn('"tag": "v0.2.0"', out)
        self.assertEqual(out.count(commit), 2, out)
        # somebody else's signature, whatever the list in the repository says
        (self.repo / release.SIGNERS_FILE).write_text(Key(self.tmp, "stranger").line)
        self.sign(Key(self.tmp, "other"))
        self.assertNotIn("Good", run(check))

    def test_two_signatures(self):
        """Both are removed and named: an old .sig2 left on GitHub would not belong to the new manifest."""
        new = Key(self.tmp, "new")
        self.sign(new, "manifest.json.sig2")
        self.clock = NOW + timedelta(days=100)
        self.refresh()
        self.assertEqual(sorted(path.name for path in self.dist.iterdir()), ["cybertron-mac-v0.2.0.tar.gz", "manifest.json"])
        self.assertIn("manifest.json.sig, manifest.json.sig2", self.said[-1])

    def test_only_the_newest_release(self):
        """Somebody who removed a later release from GitHub must not get the one before it renewed."""
        self.clock = NOW + timedelta(days=100)
        git(self.repo, "switch", "-q", "-c", "elsewhere")
        self.commit_release("0.3.0")
        git(self.repo, "switch", "-q", "main")
        before = (self.dist / "manifest.json").read_bytes()
        self.stopped("v0.2.0 is not the newest release, there is a tag v0.3.0", self.refresh)
        self.assertEqual((self.dist / "manifest.json").read_bytes(), before)

    def test_stops(self):
        self.stopped("already valid until", self.refresh)
        self.clock = NOW + timedelta(days=100)
        self.stopped("newest release is v0.2.0, not v0.3.0", self.refresh, "v0.3.0")
        self.assertTrue((self.dist / "manifest.json.sig").exists())


class CommandTests(MakeReleaseTestCase):
    def run_main(self, *arguments):
        out, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(make_release, "REPO", self.repo), contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
            try:
                status = make_release.main(["--dist", str(self.dist), *arguments])
            except SystemExit as exc:
                status = exc.code
        return status, out.getvalue(), errors.getvalue()

    def test_from_the_command_line(self):
        self.commit_release("0.2.0")
        status, out, _ = self.run_main("v0.2.0")
        self.assertEqual(status, 0)
        self.assertIn("ssh-keygen -Y sign -f <key> -n cybertron-release ", out)
        self.sign()
        status, out, _ = self.run_main("--verify", str(self.dist))
        self.assertEqual(status, 0)
        self.assertNotIn("ssh-keygen", out)
        status, _, errors = self.run_main("--refresh", "v0.2.0", "--valid-days", "1")
        self.assertEqual((status, errors[:39]), (1, "Stopped: the manifest is already valid "))

    def test_wrong_use(self):
        for arguments in ((), ("v0.2.0", "--verify", "x"), ("--verify", "x", "--manual", "y"), ("v0.2.0", "--valid-days", "0"),
                          ("v0.2.0", "--valid-days", "366"), ("v0.2.0", "--manual", ""), ("v0.2.0", "--manual", "  ")):
            self.assertEqual(self.run_main(*arguments)[0], 2, arguments)

    def test_a_full_disk_is_reported(self):
        self.commit_release("0.2.0")
        with mock.patch.object(make_release, "make_tarball", side_effect=OSError(28, "No space left on device")):
            status, _, errors = self.run_main("v0.2.0")
        self.assertEqual(status, 1)
        self.assertIn("Stopped: [Errno 28] No space left on device", errors)
        self.assertEqual(self.run_main("v0.2.0")[0], 0)
        self.sign()
        with mock.patch.object(make_release.release, "open_release", side_effect=make_release.release.ReleaseError(
                "no_tool", "It cannot be checked.", "OSError: [Errno 28] No space left on device")):
            status, _, errors = self.run_main("--verify", str(self.dist))
        self.assertEqual((status, errors), (1, "Stopped: It cannot be checked. [OSError: [Errno 28] No space left on device]\n"))

    def test_does_not_sign_and_uses_no_network(self):
        for name in ("make_release.py", "check_compat.py"):
            source = (REPO / "scripts" / name).read_text(encoding="utf-8")
            code = source.split('"""', 2)[2]
            self.assertNotRegex(code, r"fetch_latest|download_tarball|https://|git\([^)]*\"(?:tag\", \"-a|push|fetch)")
            self.assertNotRegex(code, r"subprocess\.\w+\([^)]*ssh-keygen")


class ThisRepositoryTests(MakeReleaseTestCase):
    """Two releases made from the code of this repository, the second one checked against the first."""

    def test_two_releases(self):
        for path in repository_files():
            target = self.repo / path.relative_to(REPO)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, target)
        (self.repo / release.SIGNERS_FILE).write_text(self.key.line)
        sign_library(self.repo / make_release.LIBRARY, self.key)
        (self.repo / release.COMMIT_FILE).write_text("$Format:%H$\n")       # filled in when this is an unpacked release
        make_release.read_limits((REPO / make_release.LIMITS_FILE).read_bytes())
        (self.repo / make_release.LIMITS_FILE).write_text(json.dumps(LIMITS))       # for the versions made here
        edition = release.parse_identity((REPO / release.IDENTITY_FILE).read_bytes()).edition
        for version in ("0.2.0", "0.3.0"):
            for name in release.VERSION_FILES:
                path = self.repo / name
                text, count = re.subn(r'^__version__ = ".*"$', '__version__ = "%s"' % version, path.read_text(), flags=re.M)
                self.assertEqual(count, 1)
                path.write_text(text)
            (self.repo / "docs/releases" / ("v%s.md" % version)).write_text("Version %s.\n" % version)
            git(self.repo, "add", ".")
            git(self.repo, "commit", "-q", "-m", version)
            git(self.repo, "tag", "-a", "-m", version, "v" + version)
            shutil.rmtree(self.dist, True)
            made = make_release.build(self.repo, "v" + version, self.dist, clock=lambda: NOW, say=self.said.append)
            self.assertEqual(made.name, make_release.HOST_BUNDLE)
            (self.dist / make_release.HOST_SIGNATURES[0]).write_bytes(self.key.sign(made.read_bytes(), release.HOST_NAMESPACE))
            made = make_release.build(self.repo, "v" + version, self.dist, clock=lambda: NOW, say=self.said.append)
            self.assertEqual(made.name, "manifest.json")
            self.sign()
            self.verify_keeping_what_was_said()
        self.assertIn("  v0.2.0 works with the data of the new version", self.said)
        manifest = release.parse_manifest((self.dist / "manifest.json").read_bytes())
        self.assertEqual(manifest.tarball_name, "cybertron-%s-v0.3.0.tar.gz" % edition)
        release.check_upgrade(manifest, installed="0.2.0", updater="0.2.0", layout=manifest.layout)
        self.assertLess(manifest.tarball_size, release.MAX_TARBALL)

    def verify_keeping_what_was_said(self):
        make_release.verify(self.repo, self.dist, clock=lambda: NOW, say=self.said.append)


if __name__ == "__main__":
    unittest.main()
