"""The rule that keeps program accounts from logging in over ssh (block ssh_rule in vm/provision.sh).

The block runs here with its real messages and error handling, in a temporary folder. sshd and systemctl are played.
What the played sshd knows: "sshd -t" looks at the configuration, its host keys and /run/sshd; "sshd -G", which
OpenSSH has since 9.3, only at the configuration. Ubuntu 24.04 has 9.6.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

PROVISION = Path(__file__).resolve().parent.parent / "vm" / "provision.sh"
BASH = shutil.which("bash")
RULE = "etc/ssh/sshd_config.d/50-cybertron.conf"
CONTENT = ("# Cybertron: program accounts (group cybertron-programs) never log in over ssh.\n"
           "DenyGroups cybertron-programs\n")
SSHD = """#!/bin/sh
echo "sshd $*" >> "$ROOT/calls"
case "$1" in
    -t) [ ! -e "$ROOT/bad" ] || { echo "$ROOT/etc/ssh/sshd_config: line 7: Bad configuration option: Bogus" >&2; exit 255; }
        [ ! -e "$ROOT/no-keys" ] || { echo "sshd: no hostkeys available -- exiting." >&2; exit 1; }
        [ -d "$ROOT/run/sshd" ] || { echo "Missing privilege separation directory: /run/sshd" >&2; exit 255; } ;;
    -G) [ ! -e "$ROOT/before-9.3" ] || { echo "unknown option -- G" >&2; exit 1; }
        [ ! -e "$ROOT/bad" ] || exit 255
        echo "denygroups cybertron-programs" ;;
    *) exit 1 ;;
esac
"""
SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$ROOT/calls"
case "$*" in
    "is-active --quiet ssh.service") [ -e "$ROOT/running" ] ;;
    is-active*) exit 3 ;;
    "reload ssh.service") [ ! -e "$ROOT/no-reload" ] ;;
    *) exit 1 ;;
esac
"""


def program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


@unittest.skipUnless(BASH, "bash not available")
class SshRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = PROVISION.read_text()
        cls.messages = re.search(r"^log\(\)  \{.*?^trap 'on_err [^\n]*\n", text, re.S | re.M).group(0)
        cls.block = re.search(r"# >>> ssh_rule\n(.*?)# <<< ssh_rule\n", text, re.S).group(1)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ct-ssh-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / RULE).parent.mkdir(parents=True)
        (self.root / "run").mkdir()
        program(self.root / "bin/sshd", SSHD)
        program(self.root / "bin/systemctl", SYSTEMCTL)

    def given(self, *names):
        for name in names:
            (self.root / name).touch()

    def run_it(self, call="ssh_rule", no_start=0):
        block = self.block.replace("=/etc/", "=%s/etc/" % self.root).replace("=/run/", "=%s/run/" % self.root)
        self.assertEqual(block.count(str(self.root)), 2)
        script = "set -Eeuo pipefail\numask 022\nOPT_NO_START=%d\n%s%s%s\necho goes-on\n" % (no_start, self.messages, block, call)
        done = subprocess.run([BASH, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env={"PATH": "%s/bin:/usr/bin:/bin" % self.root, "ROOT": str(self.root)})
        self.said = re.sub(r"\x1b\[[0-9;]*m", "", done.stderr)
        self.assertEqual("goes-on" in done.stdout, done.returncode == 0)
        calls = self.root / "calls"
        self.calls = calls.read_text().splitlines() if calls.exists() else []
        return done.returncode

    def assert_rule(self):
        self.assertEqual((self.root / RULE).read_text(), CONTENT)
        self.assertEqual(stat.S_IMODE((self.root / RULE).stat().st_mode), 0o644)
        self.assertEqual(os.listdir((self.root / RULE).parent), ["50-cybertron.conf"])

    def refusal(self):
        """The one line that the user reads, on the terminal or on the page."""
        line, = [line for line in self.said.splitlines() if line.startswith("[cybertron] ERROR: ")]
        self.assertNotRegex(line, r"/etc/|/run/|provisioning failed|Bogus|hostkeys")
        self.assertIn("sudo sshd -t", line)
        return line

    def test_before_anybody_has_logged_in_since_the_machine_was_started(self):
        """The VM test of January 2027: after a restart /run/sshd was not there, "sshd -t" failed because of that, and
        the rule was deleted."""
        self.assertEqual(self.run_it(), 0, self.said)
        self.assert_rule()
        self.assertEqual(self.said, "")
        self.assertEqual(stat.S_IMODE((self.root / "run/sshd").stat().st_mode), 0o755)
        self.assertEqual([call for call in self.calls if "reload" in call], [])     # it reads the rule when it starts

    def test_a_running_ssh_server_takes_the_rule_over(self):
        self.given("running")
        (self.root / "run/sshd").mkdir()
        for _ in range(2):
            self.assertEqual(self.run_it(), 0, self.said)
            self.assert_rule()
        self.assertEqual(self.calls[:3], ["sshd -t", "systemctl is-active --quiet ssh.service", "systemctl reload ssh.service"])
        self.assertEqual(self.calls[3:], self.calls[:3])
        self.assertEqual(self.said, "")

    def test_a_configuration_that_sshd_refuses(self):
        """The rule stays, with the first installation and with every later one, and the script ends."""
        for before in ("", CONTENT):
            with self.subTest(before):
                self.given("bad", "running")
                if before:
                    (self.root / RULE).write_text(before)
                self.assertEqual(self.run_it(), 1)
                self.assert_rule()
                line = self.refusal()
                self.assertIn("does not accept its configuration", line)
                self.assertIn("stays in place", line)
                self.assertIn("Repair it before you restart this machine", line)
                # what sshd says is there too, but not as a message of this script: the page shows those
                self.assertRegex(self.said, r"(?m)^sshd -t: .*line 7: Bad configuration option: Bogus$")
                self.assertEqual([call for call in self.calls if "systemctl" in call], [])

    def test_the_check_before_anything_is_changed(self):
        self.given("bad")
        self.assertEqual(self.run_it('ssh_check "Nothing was changed."'), 1)
        self.assertIn("Nothing was changed.", self.refusal())
        self.assertFalse((self.root / RULE).exists())
        os.unlink(self.root / "bad")
        self.assertEqual(self.run_it('ssh_check "Nothing was changed."'), 0)
        self.assertEqual(self.said, "")
        self.assertFalse((self.root / RULE).exists())

    def test_without_host_keys(self):
        """They can still be missing early in the first start of a machine. That says nothing about the rule."""
        self.given("no-keys")
        self.assertEqual(self.run_it(), 0, self.said)
        self.assert_rule()
        self.assertRegex(self.said, r"(?m)^\[cybertron\] WARNING: the ssh server of this machine cannot start at the moment\.")
        self.assertRegex(self.said, r"(?m)^sshd -t: sshd: no hostkeys available")
        self.assertNotIn("ERROR", self.said)
        # the check before anything is changed goes on too, and does not say that a rule is in place
        os.unlink(self.root / RULE)
        self.assertEqual(self.run_it("ssh_check x || true"), 0, self.said)
        self.assertNotIn("[cybertron]", self.said)

    def test_a_running_ssh_server_without_its_host_keys(self):
        """It cannot read its settings again. To restart it right away would end a server that still lets people in."""
        self.given("no-keys", "running", "no-reload")
        self.assertEqual(self.run_it(), 1)
        self.assert_rule()
        self.assertRegex(self.said, r"First repair what this command reports, if anything: sudo sshd -t\. Then run: sudo systemctl restart")

    def test_an_sshd_that_cannot_look_at_the_configuration_alone(self):
        """Nobody can tell what is wrong then. That counts as refused, and the rule stays all the same."""
        self.given("no-keys", "before-9.3")
        self.assertEqual(self.run_it(), 1)
        self.assert_rule()
        self.refusal()

    def test_a_running_ssh_server_that_does_not_take_it_over(self):
        """Programs could still log in: the old settings are in force. So the server of Cybertron must not start."""
        self.given("running", "no-reload")
        self.assertEqual(self.run_it(), 1)
        self.assert_rule()
        self.assertIn("did not take over the rule", self.said)
        self.assertIn("sudo systemctl restart ssh.service", self.said)

    def test_without_an_ssh_server(self):
        os.unlink(self.root / "bin/sshd")
        self.assertEqual(self.run_it(), 0, self.said)
        self.assert_rule()                              # for the day when one is installed
        self.assertFalse((self.root / "run/sshd").exists())
        shutil.rmtree(self.root / "etc/ssh/sshd_config.d")
        self.assertEqual(self.run_it("ssh_check x; ssh_rule"), 0, self.said)
        self.assertFalse((self.root / "etc/ssh/sshd_config.d").exists())

    def test_nothing_is_reloaded_with_no_start(self):
        self.given("running")
        self.assertEqual(self.run_it(no_start=1), 0, self.said)
        self.assert_rule()
        self.assertEqual(self.calls, ["sshd -t"])


class PlacementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = PROVISION.read_text()
        cls.text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        cls.main = cls.text[cls.text.index('if [ "$OPT_UNINSTALL" -eq 1 ]; then'):]

    def test_order(self):
        main = self.main
        # the updater says itself what was changed, and then it is the whole upgrade or rollback that it means
        self.assertIn("$(by_updater || printf ' Nothing was changed.')\" \\\n    || true", main)
        places = [main.index(part) for part in ("\nupdate_guard\n", "\nssh_check ", "\nlayout_mark\n", "\nssh_rule\n",
                                                "systemctl restart cybertron-firewall.service", "\nupdate_end\n",
                                                "systemctl restart cybertron.service")]
        self.assertEqual(places, sorted(places))

    def test_only_uninstall_removes_the_rule(self):
        start = self.text.index("do_uninstall() {")
        uninstall = self.text[start:self.text.index("\n}\n", start)]
        self.assertIn("/etc/ssh/sshd_config.d/50-cybertron.conf", uninstall)
        rest = self.text.replace(uninstall, "")
        self.assertNotIn("50-cybertron.conf", rest.replace('SSH_RULE="$SSH_RULE_DIR/50-cybertron.conf"', ""))
        for line in rest.splitlines():
            if re.search(r"\b(rm|unlink|truncate)\b", line):
                self.assertNotRegex(line, r"SSH_RULE|sshd_config")


if __name__ == "__main__":
    unittest.main()
