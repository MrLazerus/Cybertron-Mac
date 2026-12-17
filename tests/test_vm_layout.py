"""The layout record of vm/provision.sh (block between the layout_guard markers).

provision.sh records the layout in /etc/cybertron/layout and refuses, before it changes
anything, a machine that has Cybertron data but no record. The block runs here for real against a temp directory (ETC_DIR / DATA_DIR point into it).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PROVISION = REPO / "vm" / "provision.sh"
BASH = shutil.which("bash")

REFUSAL = ("This machine has a Cybertron installation this build does not recognise; "
           "remove it (uninstall) and install fresh. Nothing was changed.")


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


@unittest.skipUnless(BASH, "bash not available")
class LayoutGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = PROVISION.read_text()
        match = re.search(r"# >>> layout_guard\n(.*?)# <<< layout_guard\n", text, re.S)
        assert match, "layout_guard markers missing in provision.sh"
        cls.block = match.group(1)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-layout-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.etc = self.tmp / "etc" / "cybertron"
        self.data = self.tmp / "var" / "lib" / "cybertron"
        self.layout = self.etc / "layout"

    def run_provision_start(self):
        """What provision.sh does first on an install: the guard, then the record."""
        script = "\n".join([
            "set -Eeuo pipefail",
            'die() { printf "[cybertron] ERROR: %s\\n" "$*" >&2; exit 1; }',
            'INSTALL_DIR=/opt/cybertron; ETC_DIR="$1"; DATA_DIR="$2"',
            self.block,
            "layout_guard",
            "layout_mark",
            "echo provisioning-continues",
        ])
        return subprocess.run([BASH, "-c", script, "provision", str(self.etc), str(self.data)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def test_fresh_machine_writes_the_record(self):
        proc = self.run_provision_start()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("provisioning-continues", proc.stdout)
        self.assertEqual(self.layout.read_text(), "2\n")
        self.assertEqual(oct(self.layout.stat().st_mode & 0o777), "0o644")
        self.assertEqual(sorted(p.name for p in self.etc.iterdir()), ["layout"])  # nothing else, no temp file
        again = self.run_provision_start()  # a re-run of this build is an ordinary update
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.layout.read_text(), "2\n")

    def test_existing_grid_without_record_is_refused_and_nothing_changes(self):
        cases = {
            "settings": lambda: (self.etc.mkdir(parents=True), (self.etc / "cybertron.env").write_text("CYBERTRON_PORT=7717\n")),
            "empty settings folder": lambda: self.etc.mkdir(parents=True),
            "database only": lambda: (self.data.mkdir(parents=True), (self.data / "grid.db").write_bytes(b"SQLite format 3\x00")),
        }
        for name, make in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.tmp / "etc", True)
                shutil.rmtree(self.tmp / "var", True)
                make()
                before = snapshot(self.tmp)
                proc = self.run_provision_start()
                self.assertEqual(proc.returncode, 1)
                self.assertNotIn("provisioning-continues", proc.stdout)
                self.assertIn(REFUSAL, proc.stderr)
                self.assertEqual(snapshot(self.tmp), before)
                self.assertFalse(self.layout.exists())

    def test_record_present_proceeds(self):
        self.etc.mkdir(parents=True)
        self.layout.write_text("2\n")
        (self.etc / "cybertron.env").write_text("CYBERTRON_PORT=7717\n")
        self.data.mkdir(parents=True)
        (self.data / "grid.db").write_bytes(b"SQLite format 3\x00")
        proc = self.run_provision_start()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("provisioning-continues", proc.stdout)
        self.assertEqual(self.layout.read_text(), "2\n")

    def test_record_of_another_layout_is_refused(self):
        self.etc.mkdir(parents=True)
        self.layout.write_text("3\n")
        before = snapshot(self.tmp)
        proc = self.run_provision_start()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("layout '3'", proc.stderr)
        self.assertEqual(snapshot(self.tmp), before)


class LayoutGuardPlacementTests(unittest.TestCase):
    """Where provision.sh calls the guard: after --uninstall, before anything is written."""

    @classmethod
    def setUpClass(cls):
        cls.text = PROVISION.read_text()
        cls.main = cls.text[cls.text.index("# <<< layout_guard\n"):]

    def test_guard_after_the_uninstall_branch_and_before_any_change(self):
        main = self.main
        guard = main.index("\nlayout_guard\n")
        mark = main.index("\nlayout_mark\n")
        self.assertLess(main.index('if [ "$OPT_UNINSTALL" -eq 1 ]; then'), guard)  # --uninstall still works
        self.assertLess(guard, mark)
        for first_change in ("wsl_conf_set /etc/wsl.conf", "apt_update", "groupadd", "useradd",
                             'install -d -m 0755 -o root -g root "$ETC_DIR"'):
            self.assertLess(mark, main.index(first_change), first_change)
        # nothing between the guard and the record writes anything
        between = main[guard:mark]
        self.assertNotRegex(between, r"(?m)^\s*(install|mkdir|cp|mv|rm|touch|printf .*>|wsl_conf_set)\b")

    def test_uninstall_does_not_use_the_guard(self):
        start = self.text.index("do_uninstall() {")
        body = self.text[start:self.text.index("\n}\n", start)]
        self.assertNotIn("layout_guard", body)
        self.assertIn('rm -rf "$ETC_DIR"', body)  # takes the record with it

    def test_update_notes_mention_the_record(self):
        readme = (REPO / "README.md").read_text()
        notes = readme[readme.index("## Updating"):readme.index("## Operating it")]
        self.assertIn("/etc/cybertron/layout", notes)
