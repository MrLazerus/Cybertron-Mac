"""The version record and the downgrade refusal of vm/provision.sh (block version_record).

provision.sh writes /opt/cybertron/VERSION.json into the new code before it replaces the old code,
and refuses, before it changes anything, code that is older than what is installed. The block and
the code installation run here for real against temp directories, as in test_vm_layout.py.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cybertron_common import paths

REPO = Path(__file__).resolve().parent.parent
PROVISION = REPO / "vm" / "provision.sh"
BASH = shutil.which("bash")
GIT = shutil.which("git")

SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "fedcba9876543210fedcba9876543210fedcba98"
PLACEHOLDER = "$Format:%H$"


def snapshot(root: Path) -> dict:
    """Every path below root with its content (files) or None (directories)."""
    found = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            found[os.path.relpath(os.path.join(dirpath, name), root)] = None
        for name in filenames:
            path = os.path.join(dirpath, name)
            found[os.path.relpath(path, root)] = Path(path).read_bytes()
    return found


def block(text: str, name: str) -> str:
    match = re.search(r"# >>> %s\n(.*?)# <<< %s\n" % (name, name), text, re.S)
    assert match, "%s markers missing in provision.sh" % name
    return match.group(1)


def write_tree(root: Path, version: str | None, edition: str = "windows") -> None:
    """A minimal Cybertron folder, with the vm/release.json of that edition (none when it is empty)."""
    (root / "server" / "cybertron").mkdir(parents=True, exist_ok=True)
    (root / "vm").mkdir(exist_ok=True)
    line = "" if version is None else '__version__ = "%s"\n' % version
    (root / "server" / "cybertron" / "__init__.py").write_text('"""Cybertron."""\n\n' + line)
    (root / "vm" / "gridctl").write_text("#!/usr/bin/env python3\n")
    (root / "vm" / "COMMIT").write_text(PLACEHOLDER + "\n")
    shutil.copyfile(REPO / "vm" / "source-files.sh", root / "vm" / "source-files.sh")
    if edition:
        text = (REPO / "vm" / "release.json").read_text(encoding="utf-8")
        text, count = re.subn(r'("edition": )"[a-z]+"', r'\1"%s"' % edition, text)
        assert count == 1, "vm/release.json names no edition"
        (root / "vm" / "release.json").write_text(text)


class VersionsMatchTests(unittest.TestCase):
    def test_the_three_packages_have_the_same_version(self):
        found = {}
        for name in ("common/cybertron_common", "server/cybertron", "programd/cybertron_programd"):
            text = (REPO / name / "__init__.py").read_text(encoding="utf-8")
            match = re.search(r'^__version__ = "([^"]*)"$', text, re.M)
            self.assertIsNotNone(match, name)
            found[name] = match.group(1)
        self.assertEqual(len(set(found.values())), 1, found)
        self.assertRegex(next(iter(found.values())), r"\A\d+\.\d+\.\d+\Z")

    def test_path_constant(self):
        self.assertEqual(paths.VERSION_FILE, paths.INSTALL_DIR / "VERSION.json")
        self.assertIn('VERSION_FILE="$INSTALL_DIR/VERSION.json"', PROVISION.read_text())


class ProvisionRunner(unittest.TestCase):
    """Runs the start of provision.sh (both guards, the layout record) and its code installation."""

    @classmethod
    def setUpClass(cls):
        text = PROVISION.read_text()
        cls.layout = block(text, "layout_guard")
        cls.version = block(text, "version_record")
        match = re.search(r'^if \[ "\$SRC_DIR" != "\$INSTALL_DIR" \]; then\n.*?^fi\n', text, re.S | re.M)
        assert match, "code installation not found in provision.sh"
        cls.install = match.group(0)
        # the script's own error trap: an expected failure inside $( ) must not set it off
        match = re.search(r"^on_err\(\) \{\n.*?^trap [^\n]* ERR\n", text, re.S | re.M)
        assert match, "error trap not found in provision.sh"
        cls.trap = match.group(0)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-version-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = self.tmp / "src"
        self.opt = self.tmp / "opt" / "cybertron"
        self.etc = self.tmp / "etc" / "cybertron"
        self.data = self.tmp / "var" / "lib" / "cybertron"
        self.opt.parent.mkdir()
        self.bin = self.tmp / "bin"       # first on PATH: this Python, and what a test puts there
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)

    def env(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(PATH="%s:%s" % (self.bin, os.environ.get("PATH", "/usr/bin:/bin")), HOME=str(self.tmp),
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", LC_ALL="C")
        return env

    def run_block(self, body, src=None, allow=0, commit="", launcher="", released=""):
        script = "\n".join([
            "set -Eeuo pipefail",
            "umask 022",
            'log() { printf "[cybertron] %s\\n" "$*"; }',
            'warn() { printf "[cybertron] WARNING: %s\\n" "$*" >&2; }',
            'die() { printf "[cybertron] ERROR: %s\\n" "$*" >&2; exit 1; }',
            self.trap,
            'INSTALL_DIR="$1"; ETC_DIR="$2"; DATA_DIR="$3"; SRC_DIR="$4"',
            'OPT_ALLOW_DOWNGRADE="$5"; OPT_SOURCE_COMMIT="$6"; OPT_LAUNCHER="$7"; OPT_RELEASE_DATE="$8"',
            self.layout,
            self.version,
            body,
        ])
        return subprocess.run([BASH, "-c", script, "provision", str(self.opt), str(self.etc), str(self.data),
                               str(src or self.src), str(allow), commit, launcher, released],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                              env=self.env(), cwd=str(self.tmp))

    def provision(self, **options):
        """The parts of provision.sh that matter here, in its order.

        What layout_mark prints is left out: without a layout file its $(head ...) sets off the error
        trap, which reports a failure and goes on."""
        return self.run_block("\n".join(["layout_guard", "downgrade_guard", "layout_mark 2>/dev/null", self.install,
                                         "echo provisioning-continues"]), **options)

    def record(self):
        return json.loads((self.opt / "VERSION.json").read_text(encoding="utf-8"))

    def assert_installed(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("provisioning-continues", proc.stdout)


@unittest.skipUnless(BASH, "bash not available")
class VersionRecordTests(ProvisionRunner):
    def test_first_installation_from_a_folder(self):
        write_tree(self.src, "0.2.0")
        proc = self.provision()
        self.assert_installed(proc)
        self.assertEqual(proc.stderr, "")
        record = self.record()
        self.assertRegex(record.pop("installed_at"), r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
        self.assertEqual(record, {"schema": 1, "edition": "windows", "version": "0.2.0", "commit": "unknown",
                                  "source": "source", "released_at": None, "launcher": None})
        self.assertEqual(oct((self.opt / "VERSION.json").stat().st_mode & 0o777), "0o644")
        # inside the new code before the swap: nothing else is left next to it
        self.assertEqual([p.name for p in self.opt.parent.iterdir()], ["cybertron"])

    def test_edition_is_the_repository_the_code_came_from(self):
        write_tree(self.src, "0.2.0", "mac")
        # a Cybertron-Mac folder installed from Windows is still the mac edition
        self.assert_installed(self.provision(launcher="windows:0.2.0"))
        self.assertEqual(self.record()["edition"], "mac")
        self.assertEqual(self.record()["launcher"], {"kind": "windows", "version": "0.2.0"})
        write_tree(self.src, "0.2.0", "windows")
        self.assert_installed(self.provision())
        self.assertEqual(self.record()["edition"], "windows")

    def test_edition_of_a_folder_that_does_not_say_it(self):
        write_tree(self.src, "0.2.0", "")
        proc = self.provision()
        self.assert_installed(proc)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(self.record()["edition"], "windows")

    def test_options_of_a_release(self):
        write_tree(self.src, "0.2.0")
        self.assert_installed(self.provision(commit=SHA, launcher="mac:0.2.0", released="2026-12-31T00:00:00Z"))
        record = self.record()
        self.assertEqual((record["source"], record["released_at"]), ("release", "2026-12-31T00:00:00Z"))
        self.assertEqual(record["commit"], SHA)
        self.assertEqual(record["launcher"], {"kind": "mac", "version": "0.2.0"})
        # the next plain run is no release any more
        self.assert_installed(self.provision())
        self.assertEqual((self.record()["source"], self.record()["released_at"]), ("source", None))

    def test_launcher_is_carried_over_and_replaced(self):
        write_tree(self.src, "0.2.0")
        self.assert_installed(self.provision(launcher="mac:0.2.0"))
        write_tree(self.src, "0.3.0")
        self.assert_installed(self.provision())
        self.assertEqual((self.record()["version"], self.record()["launcher"]),
                         ("0.3.0", {"kind": "mac", "version": "0.2.0"}))
        self.assert_installed(self.provision(launcher="mac:0.3.0"))
        self.assertEqual(self.record()["launcher"], {"kind": "mac", "version": "0.3.0"})

    def test_a_damaged_record_is_replaced(self):
        write_tree(self.src, "0.2.0")
        for text in ("", "{not json", "[]", "null", '{"launcher": "mac:0.2.0"}', '{"launcher": {"kind": "mac"}}',
                     '{"launcher": {"kind": "mac", "version": 2}}',
                     '{"launcher": {"kind": "mac", "version": "1\\", \\"x\\": \\"y"}}',
                     '{"launcher": {"kind": "other", "version": "0.2.0"}}', "\udcff"):
            with self.subTest(text):
                shutil.rmtree(self.opt, True)
                write_tree(self.opt, "0.2.0")
                (self.opt / "VERSION.json").write_bytes(text.encode("utf-8", "surrogateescape"))
                self.assert_installed(self.provision())
                self.assertEqual((self.record()["version"], self.record()["launcher"]), ("0.2.0", None))

    def test_a_run_of_the_installed_copy_keeps_the_record(self):
        write_tree(self.opt, "0.2.0")
        (self.opt / "VERSION.json").write_text('{"schema": 1, "version": "0.2.0", "commit": "%s"}\n' % SHA)
        before = snapshot(self.opt)
        # also with options, and also when the record and the code do not agree
        self.assert_installed(self.provision(src=self.opt, commit=OTHER_SHA, launcher="mac:0.9.0"))
        self.assertEqual(snapshot(self.opt), before)
        (self.opt / "VERSION.json").write_text('{"schema": 1, "version": "0.9.0"}\n')
        self.assert_installed(self.provision(src=self.opt))
        self.assertEqual(self.record(), {"schema": 1, "version": "0.9.0"})

    def test_an_incomplete_copy_keeps_the_old_code_and_its_record(self):
        write_tree(self.opt, "0.2.0")
        (self.opt / "VERSION.json").write_text('{"version": "0.2.0"}\n')
        write_tree(self.src, "0.3.0")
        (self.src / "vm" / "gridctl").unlink()
        before = snapshot(self.opt)
        proc = self.provision()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("is incomplete", proc.stderr)
        self.assertEqual(snapshot(self.opt), before)

    def test_a_record_in_the_source_folder_is_never_taken_over(self):
        """A folder copied back from /opt/cybertron carries the record of the old installation."""
        write_tree(self.src, "0.2.0")
        outside = self.tmp / "outside"
        outside.write_text("keep")
        for make in (lambda p: p.write_text('{"version": "9.9.9"}'), lambda p: p.symlink_to(outside)):
            target = self.src / "VERSION.json"
            if target.is_symlink() or target.exists():
                target.unlink()
            make(target)
            self.assert_installed(self.provision())
            self.assertEqual(self.record()["version"], "0.2.0")
            self.assertFalse((self.opt / "VERSION.json").is_symlink())
        self.assertEqual(outside.read_text(), "keep")


@unittest.skipUnless(BASH, "bash not available")
class SourceCommitTests(ProvisionRunner):
    def commit_of(self, **options):
        proc = self.run_block('printf "%s" "$(source_commit)"', **options)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return proc.stdout

    def git(self, *args, cwd=None):
        return subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
                              + list(args), cwd=str(cwd or self.src), env=self.env(), check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def checkout(self):
        write_tree(self.src, "0.2.0")
        (self.src / ".gitignore").write_text("*.log\n")
        (self.src / ".gitattributes").write_text((REPO / ".gitattributes").read_text())
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "x")
        return self.git("rev-parse", "HEAD").decode().strip()

    def test_commit_file_of_a_downloaded_archive(self):
        write_tree(self.src, "0.2.0")
        self.assertEqual(self.commit_of(), "unknown")          # not filled in: no archive
        for text, expected in ((SHA + "\n", SHA), (SHA + "\r\n", SHA), ("", "unknown"), (SHA[:12] + "\n", "unknown"),
                               ('"%s' % SHA, "unknown"), ("g" * 40, "unknown")):
            (self.src / "vm" / "COMMIT").write_bytes(text.encode())
            self.assertEqual(self.commit_of(), expected, text)
        (self.src / "vm" / "COMMIT").unlink()
        self.assertEqual(self.commit_of(), "unknown")

    def test_option_wins(self):
        write_tree(self.src, "0.2.0")
        (self.src / "vm" / "COMMIT").write_text(OTHER_SHA + "\n")
        self.assertEqual(self.commit_of(commit=SHA), SHA)
        self.assertEqual(self.commit_of(commit=SHA + "-dirty"), SHA + "-dirty")

    def test_the_committed_file_is_filled_in_by_git_archive(self):
        # (the placeholder in a checkout, a commit in a downloaded archive)
        self.assertRegex((REPO / "vm" / "COMMIT").read_text(), r"\A(\$Format:%H\$|[0-9a-f]{40})\n\Z")
        self.assertRegex((REPO / ".gitattributes").read_text(), r"(?m)^vm/COMMIT\s.*\bexport-subst\b")

    @unittest.skipUnless(GIT, "git not available")
    def test_git_archive_of_a_checkout(self):
        head = self.checkout()
        archive = self.tmp / "archive.tar"
        archive.write_bytes(self.git("archive", "HEAD"))
        out = self.tmp / "unpacked"
        out.mkdir()
        subprocess.run(["tar", "-xf", str(archive), "-C", str(out)], check=True)
        self.assertEqual(self.commit_of(src=out), head)

    @unittest.skipUnless(GIT, "git not available")
    def test_checkout(self):
        head = self.checkout()
        index = self.src / ".git" / "index"
        os.utime(self.src / "vm" / "gridctl", (1, 1))          # git would like to refresh its index
        before = index.read_bytes()
        self.assertEqual(self.commit_of(), head)
        self.assertEqual(index.read_bytes(), before)           # root only looks at the user's checkout
        self.assertEqual(self.commit_of(commit=SHA), SHA)
        (self.src / "run.log").write_text("x")                 # ignored, and not copied either
        self.assertEqual(self.commit_of(), head)
        (self.src / "new.py").write_text("x = 1\n")
        self.assertEqual(self.commit_of(), head + "-dirty")
        self.git("config", "status.showUntrackedFiles", "no")
        self.assertEqual(self.commit_of(), head + "-dirty")
        (self.src / "new.py").unlink()
        self.assertEqual(self.commit_of(), head)
        (self.src / "vm" / "gridctl").write_text("changed\n")
        self.assertEqual(self.commit_of(), head + "-dirty")

    @unittest.skipUnless(GIT, "git not available")
    def test_checkout_that_git_cannot_read(self):
        self.checkout()
        fake = self.bin / "git"
        fake.write_text("#!/bin/sh\necho 'fatal: detected dubious ownership in repository' >&2\nexit 128\n")
        fake.chmod(0o755)
        self.assertEqual(self.commit_of(), "unknown")
        # the commit is known but not whether the files still are that commit
        fake.write_text('#!/bin/sh\ncase "$*" in *rev-parse*) echo %s ;; *) exit 128 ;; esac\n' % SHA)
        self.assertEqual(self.commit_of(), "unknown")

    @unittest.skipUnless(GIT, "git not available")
    def test_a_folder_inside_another_checkout_does_not_take_its_commit(self):
        self.checkout()
        inner = self.src / "downloads" / "cybertron"
        inner.mkdir(parents=True)
        write_tree(inner, "0.2.0")
        self.assertEqual(self.commit_of(src=inner), "unknown")


@unittest.skipUnless(BASH, "bash not available")
class DowngradeTests(ProvisionRunner):
    def install_old_grid(self, version="0.2.0", record=True):
        write_tree(self.opt, version)
        if record:
            (self.opt / "VERSION.json").write_text(json.dumps({"schema": 1, "version": version, "commit": SHA}) + "\n")
        self.etc.mkdir(parents=True)
        (self.etc / "layout").write_text("2\n")
        (self.etc / "cybertron.env").write_text("CYBERTRON_PORT=7717\n")
        self.data.mkdir(parents=True)
        (self.data / "grid.db").write_bytes(b"SQLite format 3\x00")

    def test_older_code_is_refused_and_nothing_changes(self):
        for record in (True, False):
            with self.subTest(record=record):
                for path in (self.opt, self.etc, self.data, self.src):
                    shutil.rmtree(path, True)
                self.install_old_grid(record=record)
                write_tree(self.src, "0.1.9")
                before = snapshot(self.tmp)
                proc = self.provision(launcher="mac:0.1.9", commit=OTHER_SHA)
                self.assertEqual(proc.returncode, 1)
                self.assertNotIn("provisioning-continues", proc.stdout)
                for needle in ("0.1.9", "0.2.0", "--allow-downgrade", "-AllowDowngrade", "was not changed"):
                    self.assertIn(needle, proc.stderr)
                self.assertEqual(snapshot(self.tmp), before)

    def test_older_code_is_installed_on_request(self):
        self.install_old_grid()
        write_tree(self.src, "0.1.9")
        proc = self.provision(allow=1)
        self.assert_installed(proc)
        self.assertIn("WARNING", proc.stderr)
        self.assertEqual(self.record()["version"], "0.1.9")

    def test_same_and_newer_versions_are_installed(self):
        self.install_old_grid()
        for version in ("0.2.0", "0.2.0", "0.2.1", "0.10.0", "1.0.0"):
            write_tree(self.src, version)
            proc = self.provision()
            self.assert_installed(proc)
            self.assertEqual(proc.stderr, "", version)
            self.assertEqual(self.record()["version"], version)

    def test_the_record_decides_and_the_code_is_the_fallback(self):
        self.install_old_grid("0.2.0")
        write_tree(self.src, "0.2.5")
        (self.opt / "VERSION.json").write_text('{"version": "0.3.0"}')
        self.assertEqual(self.provision().returncode, 1)
        for text in ("{not json", '{"version": ""}', '{"version": 3}', '{"version": "x; rm"}', "{}"):
            write_tree(self.opt, "0.3.0")
            (self.opt / "VERSION.json").write_text(text)
            self.assertEqual(self.provision().returncode, 1, text)
        write_tree(self.opt, "0.2.0")
        self.assert_installed(self.provision())

    def test_an_unreadable_installed_version_does_not_block_a_repair(self):
        self.install_old_grid(record=False)
        write_tree(self.opt, None)
        write_tree(self.src, "0.1.0")
        proc = self.provision()
        self.assert_installed(proc)
        self.assertIn("WARNING", proc.stderr)
        # the code is gone but the data is there (deleted by hand, power lost during the swap)
        shutil.rmtree(self.opt)
        proc = self.provision()
        self.assert_installed(proc)
        self.assertIn("WARNING", proc.stderr)
        # neither code nor data: a first installation that stopped early
        shutil.rmtree(self.opt)
        (self.data / "grid.db").unlink()
        proc = self.provision()
        self.assert_installed(proc)
        self.assertEqual(proc.stderr, "")

    def test_a_folder_that_changes_after_the_check_is_not_installed(self):
        """Minutes pass between the check and the copy; somebody checks out an older tag in between."""
        self.install_old_grid()
        for version in ("0.1.9", "0.2.2", None):
            with self.subTest(version):
                write_tree(self.src, "0.2.1")
                write_tree(self.tmp / "other", version)
                before = snapshot(self.opt)
                proc = self.run_block("\n".join([
                    "downgrade_guard", 'cp "%s" "$SRC_DIR/server/cybertron/__init__.py"'
                    % (self.tmp / "other" / "server" / "cybertron" / "__init__.py"), self.install]))
                self.assertEqual(proc.returncode, 1)
                self.assertIn("changed while this script was running", proc.stderr)
                self.assertEqual(snapshot(self.opt), before)
                self.assertEqual([p.name for p in self.opt.parent.iterdir()], ["cybertron"])

    def test_a_source_without_a_version_is_refused(self):
        self.install_old_grid()
        for allow in (0, 1):
            write_tree(self.src, None)
            before = snapshot(self.tmp)
            proc = self.provision(allow=allow)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("cannot read the version", proc.stderr)
            self.assertEqual(snapshot(self.tmp), before)

    def test_comparison(self):
        pairs = (("0.1.0", "0.2.0", True), ("0.2.0", "0.1.0", False), ("0.2.0", "0.2.0", False),
                 ("0.9.0", "0.10.0", True), ("0.10.0", "0.9.0", False), ("1.0", "1.0.0", False),
                 ("1.0", "1.0.1", True), ("1.0.1", "1.0", False), ("0.2.0-rc1", "0.2.0", False),
                 ("0.2.0", "0.2.0-rc1", False), ("0.1.9-rc1", "0.2.0", True), ("0.08.0", "0.9.0", True))
        body = "\n".join("version_older '%s' '%s' && echo true || echo false" % pair[:2] for pair in pairs)
        proc = self.run_block(body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), [str(pair[2]).lower() for pair in pairs])


class PlacementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = PROVISION.read_text()
        cls.main = cls.text[cls.text.index("# <<< version_record\n"):]

    def test_guard_before_any_change_and_not_for_uninstall(self):
        main = self.main
        guard = main.index("\ndowngrade_guard\n")
        self.assertLess(main.index('if [ "$OPT_UNINSTALL" -eq 1 ]; then'), guard)
        self.assertLess(main.index("\nlayout_guard\n"), guard)
        self.assertLess(guard, main.index("\nlayout_mark\n"))
        start = self.text.index("do_uninstall() {")
        self.assertNotIn("downgrade_guard", self.text[start:self.text.index("\n}\n", start)])

    def test_record_is_written_before_the_swap(self):
        write = self.main.index('version_record_write "$staging"')
        self.assertLess(self.main.index('is incomplete"'), write)
        self.assertLess(write, self.main.index('mv "$INSTALL_DIR" "$old"'))


@unittest.skipUnless(BASH, "bash not available")
class OptionTests(unittest.TestCase):
    def run_provision(self, *args):
        return subprocess.run([BASH, str(PROVISION)] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)

    def test_bad_values_stop_before_anything_else(self):
        cases = {
            "--source-commit": ("", "abc", SHA.upper(), SHA + "0", SHA + "-x", SHA + "\nx", SHA + "\n"),
            "--launcher": ("", "mac", "linux:0.2.0", "mac:", "mac:x", "mac:0.2.0 x", 'mac:0"', "mac:0.2.0\nx",
                           "mac:0.2.0\n"),
            "--release-date": ("", "2026-12-31", "2026-12-31T00:00:00+01:00", "yesterday", "2026-12-31T00:00:00Z\nx",
                               "2026-12-31T00:00:00Z\n"),
        }
        for option, values in cases.items():
            for value in values:
                for args in ((option, value), (option + "=" + value,)):
                    with self.subTest(args=args):
                        proc = self.run_provision(*args)
                        self.assertEqual(proc.returncode, 1)
                        self.assertIn("ERROR", proc.stderr)
                        self.assertIn(option, proc.stderr)
            proc = self.run_provision(option)                  # the last word of the command line
            self.assertEqual(proc.returncode, 1)
            self.assertIn(option + " needs a value", proc.stderr)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "would start provisioning as root")
    def test_good_values_are_accepted(self):
        for args in (("--source-commit", SHA), ("--source-commit=" + SHA + "-dirty",), ("--launcher", "mac:0.2.0"),
                     ("--launcher=windows:0.2.0-rc1",), ("--release-date", "2026-12-31T00:00:00Z"), ("--allow-downgrade",)):
            proc = self.run_provision(*args)
            self.assertEqual(proc.returncode, 1, args)
            self.assertIn("run as root", proc.stderr, args)    # the first check after the options

    def test_help_explains_them(self):
        text = self.run_provision("--help").stdout
        for option in ("--allow-downgrade", "--source-commit", "--launcher", "--release-date"):
            self.assertIn(option, text)


class DocumentationTests(unittest.TestCase):
    def test_update_notes(self):
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        notes = " ".join(readme[readme.index("## Updating"):readme.index("## Operating it")].split())
        for needle in ("VERSION.json", "--allow-downgrade", "-AllowDowngrade",
                       "Do not change the grid by hand while an upgrade is running"):
            self.assertIn(needle, notes)
        spec = (REPO / "SPEC.md").read_text(encoding="utf-8")
        self.assertIn("/opt/cybertron/VERSION.json", spec[spec.index("## 9. Version record"):spec.index("## Deviations")])


if __name__ == "__main__":
    unittest.main()
