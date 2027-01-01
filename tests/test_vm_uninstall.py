"""What "provision.sh --uninstall" does with the accounts of an installation from before the first published version
(block old_programs in vm/provision.sh): they stay with their files, locked, unless somebody asks to delete them.

The block runs here for real on a list of accounts and homes in a temporary folder. The commands that change accounts
are played.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PROVISION = Path(__file__).resolve().parent.parent / "vm" / "provision.sh"
BASH = shutil.which("bash")
OLD = ("bot-scout", "bot-forge", "bot-tuner")
ACCOUNTS = {        # name: (home, groups)
    "root": ("/root", "root"),
    "owner": ("/home/owner", "owner sudo"),
    **{name: ("/home/" + name, "%s ngbots" % name) for name in OLD},
    # not ours, however much the names are alike
    "bot-other": ("/home/bot-other", "bot-other"),
    "bot-mail": ("/srv/mail", "bot-mail ngbots"),
    "bot-Upper": ("/home/bot-Upper", "bot-Upper ngbots"),
    "bot-": ("/home/bot-", "bot- ngbots"),
    "robot-scout": ("/home/robot-scout", "robot-scout ngbots"),
    "program-scout": ("/home/program-scout", "program-scout cybertron-programs ngbots"),
    "helper": ("/home/helper", "helper ngbots"),
}
COMMANDS = {
    "id": 'case "$1" in -nG) cat "$ROOT/groups/$2" ;; *) [ -e "$ROOT/groups/$2" ] ;; esac',
    "usermod": '[ ! -e "$ROOT/no-lock" ]',
    # "running" has one line for each time that something of this account is still there. 1: nothing was found.
    "pkill": '[ -s "$ROOT/running" ] || exit 1\nsed 1d "$ROOT/running" > "$ROOT/rest" && mv "$ROOT/rest" "$ROOT/running"',
    "userdel": '[ ! -e "$ROOT/no-delete" ] && [ ! -s "$ROOT/running" ] || exit 8\n'
               '[ "$1" = --remove ] && rm -r "$ROOT/groups/$2" && [ ! -e "$ROOT/no-files" ] && rm -r "$ROOT/home/$2" || exit 12',
    "getent": 'printf "ngbots:x:990:%s\\n" "$(grep -lw ngbots "$ROOT"/groups/* | sed "s|.*/||" | tr "\\n" ",")"',
    "groupdel": "",
}


@unittest.skipUnless(BASH, "bash not available")
class OldProgramsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = PROVISION.read_text()
        cls.messages = re.search(r"^log\(\)  \{.*?^die\(\)[^\n]*\n", cls.text, re.S | re.M).group(0)
        cls.block = re.search(r"# >>> old_programs\n(.*?)# <<< old_programs\n", cls.text, re.S).group(1)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ct-uninstall-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        for name in ("bin", "groups", "home"):
            (self.root / name).mkdir()
        for name, text in COMMANDS.items():
            path = self.root / "bin" / name
            path.write_text('#!/bin/sh\n[ %s = id ] || echo "%s $*" >> "$ROOT/calls"\n%s\n' % (name, name, text))
            path.chmod(0o755)
        self.accounts(ACCOUNTS)

    def accounts(self, accounts):
        (self.root / "passwd").write_text("".join(
            "%s:x:%d:1000:Cybertron, %s:%s:/bin/bash\n" % (name, 1000 + number, name, home)
            for number, (name, (home, _)) in enumerate(accounts.items())))
        for name, (home, groups) in accounts.items():
            (self.root / "groups" / name).write_text(groups + "\n")
            (self.root / "home" / name).mkdir()
            (self.root / "home" / name / "work.txt").write_text("work of %s\n" % name)

    def homes(self):
        return {path.name: (path / "work.txt").read_text() for path in (self.root / "home").iterdir()}

    def run_it(self, remove=0):
        script = "set -uo pipefail\nOPT_REMOVE_OLD=%d\n%s%s\nold_programs_lock\nold_programs_end\n" % (
            remove, self.messages, self.block.replace("=/etc/passwd\n", '="$ROOT/passwd"\n'))
        self.assertIn('"$ROOT/passwd"', script)
        done = subprocess.run([BASH, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env={"PATH": "%s/bin:/usr/bin:/bin" % self.root, "ROOT": str(self.root)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.said = re.sub(r"\x1b\[[0-9;]*m", "", done.stdout)
        calls = self.root / "calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def test_they_stay_with_all_their_files(self):
        before = self.homes()
        calls = self.run_it()
        self.assertEqual(self.homes(), before)
        self.assertEqual(calls, [call for name in OLD for call in ("usermod --expiredate 1 " + name, "pkill -KILL -U " + name)])
        *locked, kept, _ = self.said.splitlines()
        self.assertEqual(locked, ["[cybertron] locked the account %s, a program of an older version" % name for name in OLD])
        self.assertEqual(kept, "[cybertron] Kept: the accounts of programs from an older version, with their files in /home: %s."
                         % " ".join(OLD))
        self.assertIn("sudo userdel --remove <account>", self.said)
        # by the time somebody follows this advice, a new grid can be here, and --uninstall would delete that
        self.assertNotIn("--uninstall", self.said)
        self.assertNotIn("WARNING", self.said)

    def test_they_are_deleted_when_somebody_asks_for_it(self):
        before = self.homes()
        calls = self.run_it(remove=1)
        self.assertEqual(self.homes(), {name: text for name, text in before.items() if name not in OLD})
        self.assertEqual([call for call in calls if call.startswith("userdel")], ["userdel --remove " + name for name in OLD])
        self.assertNotIn("Kept", self.said)
        for name in OLD:
            self.assertIn("deleting %s, a program of an older version (account and home)" % name, self.said)
        self.assertNotIn("groupdel ngbots", calls)      # somebody else is in that group here

    def test_the_group_goes_with_the_last_of_them(self):
        shutil.rmtree(self.root / "groups")
        shutil.rmtree(self.root / "home")
        (self.root / "groups").mkdir()
        (self.root / "home").mkdir()
        self.accounts({name: ACCOUNTS[name] for name in ("root", "owner", *OLD)})
        self.assertNotIn("groupdel ngbots", self.run_it())
        self.assertIn("groupdel ngbots", self.run_it(remove=1))
        self.assertEqual(set(self.homes()), {"root", "owner"})

    def test_an_account_that_cannot_be_deleted_is_named(self):
        (self.root / "no-delete").touch()
        self.run_it(remove=1)
        for name in OLD:
            self.assertIn("WARNING: could not remove the account " + name, self.said)
        self.assertIn("Kept: ", self.said)

    def test_files_that_cannot_be_deleted_are_named(self):
        """The account is gone then, and there is nothing that "userdel" could still do."""
        (self.root / "no-files").touch()
        self.run_it(remove=1)
        for name in OLD:
            self.assertIn("WARNING: the account %s is deleted, but not all of its files: see /home/%s" % (name, name), self.said)
        self.assertNotIn("Kept: ", self.said)

    def test_it_waits_until_nothing_is_running_any_more(self):
        """A process does not end at once, and userdel refuses an account that still has one."""
        (self.root / "running").write_text("x\n" * 3)
        calls = self.run_it(remove=1)
        self.assertEqual(calls.count("pkill -KILL -U bot-scout"), 4)
        self.assertEqual(calls.count("pkill -KILL -U bot-forge"), 1)
        self.assertEqual(set(self.homes()), set(ACCOUNTS) - set(OLD))

    def test_an_account_that_cannot_be_locked_is_named(self):
        (self.root / "no-lock").touch()
        self.run_it()
        self.assertIn("WARNING: could not lock the account bot-scout", self.said)
        self.assertNotIn("locked the account", self.said)
        self.assertEqual(len(self.homes()), len(ACCOUNTS))

    def test_a_machine_that_never_had_such_a_version(self):
        (self.root / "passwd").write_text("root:x:0:0:root:/root:/bin/bash\nprogram-scout:x:1001:1001::/home/program-scout:/bin/bash\n")
        calls = self.run_it()
        self.assertEqual((self.said, [call for call in calls if call.startswith(("usermod", "pkill", "userdel"))]), ("", []))


class TextTests(unittest.TestCase):
    """The rest of it cannot run here."""

    @classmethod
    def setUpClass(cls):
        text = PROVISION.read_text()
        cls.text = text
        start = text.index("do_uninstall() {")
        cls.uninstall = text[start:text.index("\n}\n", start)]

    def test_what_cybertron_gave_them_is_taken_away(self):
        for text in ("'cybertron-botd@*'", "'cybertron-botd@.service'", "/etc/sudoers.d/cybertron-bot-*"):
            self.assertIn(text, self.uninstall)
        order = [self.uninstall.index(text) for text in (
            "systemctl stop cybertron.service", 'systemctl kill --kill-whom=all --signal=KILL "$unit"', 'systemctl disable --now "$unit" >/dev/null 2>&1 || true\n    done\n    while',
            "\n    old_programs_lock\n", "cybertron-firewall.service >/dev/null", "nft delete table", "\n    old_programs_end")]
        self.assertEqual(order, sorted(order))
        self.assertEqual(self.uninstall.rstrip().splitlines()[-1].strip(), "old_programs_end")

    @unittest.skipUnless(BASH, "bash not available")
    def test_the_option_alone_does_nothing(self):
        done = subprocess.run([BASH, str(PROVISION), "--remove-old-programs"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("--remove-old-programs only works together with --uninstall", done.stderr)

    def test_it_is_described(self):
        repo = PROVISION.parent.parent
        help_text = self.text[:self.text.index("set -Eeuo pipefail")]
        for name, text in (("help", help_text), ("README.md", (repo / "README.md").read_text()),
                           ("SPEC.md", (repo / "SPEC.md").read_text()), ("windows", (repo / "windows/README.md").read_text())):
            for part in ("--remove-old-programs", "bot-<name>"):
                self.assertTrue(part in text, "%s is not in %s" % (part, name))


if __name__ == "__main__":
    unittest.main()
