"""What surrounds the updater (SPEC section 12): gridctl, provision.sh, the units, the command line, and its
real processes. test_update.py and test_update_recovery.py have the upgrade itself."""
from __future__ import annotations

import contextlib
import fcntl
import http.server
import io
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from cybertron import app as server_app
from cybertron_common import paths, release
from release_support import Key, needs_ssh_keygen
from update_support import NEW, OLD, REPO, TAG, UPDATER, Crash, build_grid, code_tree, link, load_script, load_updater, picture, put

PROVISION = REPO / "vm/provision.sh"
GRIDCTL = REPO / "vm/gridctl"
UNITS = ("cybertron-update.service", "cybertron-update-boot.service", "cybertron-update-recover.service")
BASH = shutil.which("bash")
STATE = "var/lib/cybertron-update/"
TRUST = "usr/local/lib/cybertron-update/"
STATES = ("preflight", "downloading", "verifying", "backing_up", "installing", "checking", "committing", "rolling_back")


def block(name: str) -> str:
    match = re.search(r"# >>> %s\n(.*?)# <<< %s\n" % (name, name), PROVISION.read_text(), re.S)
    assert match, name
    return match.group(1)


def code(path: Path) -> str:
    return "\n".join(line for line in path.read_text().splitlines() if not line.lstrip().startswith("#"))


class FolderCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ct-vm-update-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)


class GridctlTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.gridctl = load_script(GRIDCTL, "gridctl_under_test", GRIDCTL_ROOT=str(self.root))
        self.commands = []
        self.unit_states = "inactive\nfailed\ninactive\n"
        self.fail = ""

        def run(command, check=True, input_text=None, timeout=120):
            text = " ".join(command)
            if text.startswith("systemctl show"):
                return 0, self.unit_states, ""
            self.commands.append(text)
            if self.fail and self.fail in text:
                raise self.gridctl.GridError("it failed")
            return 0, "", ""
        self.gridctl.run = run
        put(self.root / TRUST / "0.2.0/release-signers", "a key")
        link(self.root / TRUST / "current", "0.2.0")
        self.setting("CYBERTRON_WEB_UPDATES=on")
        put(self.root / "opt/cybertron/VERSION.json", '{"version": "0.2.0"}')
        (self.root / STATE).mkdir(parents=True)

    def setting(self, *lines):
        put(self.root / "etc/cybertron/cybertron.env", "\n".join(["CYBERTRON_BIND=127.0.0.1", *lines]) + "\n")

    def call(self, *arguments):
        output = io.StringIO()
        with mock.patch.dict(os.environ), contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            number = self.gridctl.main(["gridctl", *arguments])
        return number, json.loads(output.getvalue())

    def ok(self, *arguments):
        number, data = self.call(*arguments)
        self.assertEqual(number, 0, data)
        return data

    def refused(self, *arguments):
        number, data = self.call(*arguments)
        self.assertEqual(number, 1, data)
        return data["error"]

    def file(self, name):
        path = self.root / STATE / name
        return json.loads(path.read_text()) if path.exists() else None

    def marker(self, state):
        put(self.root / STATE / "in-progress.json", json.dumps({"state": state}), 0o600)

    def test_policy(self):
        for lines, allowed in (
                ([], False), (["CYBERTRON_WEB_UPDATES="], False), (["#CYBERTRON_WEB_UPDATES=on"], False),
                (["CYBERTRON_WEB_UPDATES=off"], False), (["CYBERTRON_WEB_UPDATES=yes"], False),
                (["CYBERTRON_WEB_UPDATES=1"], False), (["CYBERTRON_WEB_UPDATES=on off"], False),
                (["CYBERTRON_WEB_UPDATES=on"], True), (["CYBERTRON_WEB_UPDATES=ON"], True), (['CYBERTRON_WEB_UPDATES="on"'], True),
                (["CYBERTRON_WEB_UPDATES=on", "CYBERTRON_WEB_UPDATES=off"], False),
                (["CYBERTRON_WEB_UPDATES=off", "CYBERTRON_WEB_UPDATES=on"], True)):
            # who can reach the grid, and with what password, changes nothing: root has to switch this on
            for access in (["CYBERTRON_AUTH=none"], ["CYBERTRON_AUTH=password"],
                           ["CYBERTRON_AUTH=none", "CYBERTRON_BIND=0.0.0.0", "CYBERTRON_ALLOW_FROM=10.0.0.0/8"]):
                with self.subTest(lines=lines, access=access):
                    self.setting(*lines, *access)
                    found = self.ok("update-policy")
                    self.assertIs(found["allowed"], allowed)
                    self.assertEqual(bool(found["reason"]), not allowed)
                    if not allowed:
                        self.refused("update-wait", TAG)
                        self.refused("update-apply", TAG)
        self.assertEqual((self.file("status.json"), self.file("request.json"), self.commands), (None, None, []))
        self.setting()
        self.assertIn("gridctl update-web on", self.ok("update-policy")["reason"])

    def test_the_switch(self):
        """Its own file decides, then the line in cybertron.env."""
        switch = self.root / "etc/cybertron/web-updates"
        settings = self.root / "etc/cybertron/cybertron.env"
        for line in ("", "CYBERTRON_WEB_UPDATES=on", "CYBERTRON_WEB_UPDATES=off"):
            self.setting(line)
            before = settings.read_text()
            self.ok("update-web", "on")
            self.assertEqual((switch.read_text(), switch.stat().st_mode & 0o777), ("on\n", 0o644))
            found = self.ok("update-policy")
            self.assertEqual([found[name] for name in ("allowed", "reason", "locked", "can_switch")], [True, "", False, True])
            self.ok("update-web", "off")
            self.assertFalse(self.ok("update-policy")["allowed"])
            self.refused("update-apply", TAG)
            self.assertEqual(settings.read_text(), before)
            switch.unlink()
        self.setting("CYBERTRON_WEB_UPDATES=on")
        for damaged in ("", "yes", "on off", "\u00e9"):
            put(switch, damaged)
            self.assertFalse(self.ok("update-policy")["allowed"], damaged)
        for arguments in ((), ("maybe",), ("on", "off"), ("ON",)):
            self.assertEqual(self.call("update-web", *arguments)[0], 2)

    def test_the_switch_and_an_upgrade(self):
        for state in STATES:
            self.marker(state)
            (self.ok if state in self.gridctl.UPDATE_EARLY else self.refused)("update-web", "on")
            self.ok("update-web", "off")
        # a running upgrade holds the lock for minutes, and off does not wait for it
        with mock.patch.object(self.gridctl, "acquire_lock", side_effect=AssertionError("it waited")):
            self.ok("update-web", "off")
            self.ok("feature-lock")

    def test_the_lock_comes_first(self):
        self.ok("update-web", "on")
        locked = self.ok("feature-lock", "web-updates", "on")
        self.assertEqual(locked["locks"], {"web-updates": True, "gpu": False, "sudo": False})
        self.assertIn("feature-lock sudo on", locked["note"])
        found = self.ok("update-policy")
        self.assertEqual((found["allowed"], found["locked"], found["can_switch"]), (False, True, False))
        self.assertIn("locked", self.refused("update-web", "on"))
        self.assertIn("locked", self.refused("update-apply", TAG))
        self.ok("update-web", "off")
        self.ok("feature-lock", "sudo", "on")
        self.assertNotIn("note", self.ok("feature-lock", "gpu", "on"))
        self.ok("feature-lock", "web-updates", "off")
        self.assertEqual(self.ok("feature-lock")["locks"], {"web-updates": False, "gpu": True, "sudo": True})
        for arguments in (("web-updates",), ("other", "on"), ("../x", "on"), ("gpu", "maybe"), ("gpu", "on", "x")):
            self.assertEqual(self.call("feature-lock", *arguments)[0], 2, arguments)

    def test_who_may_lock(self):
        names = {1001: "cybertron", 1002: "program-scout", 1003: "somebody", 1004: "strange"}
        found = lambda uid: types.SimpleNamespace(pw_name=names[uid])
        with mock.patch.object(self.gridctl.pwd, "getpwuid", found), \
                mock.patch.object(self.gridctl, "user_in_program_group", lambda name: name == "strange"):
            for uid, allowed in (("1001", False), ("1002", False), ("1003", True), ("1004", False), ("77", False), ("x", False)):
                with self.subTest(uid), mock.patch.dict(os.environ, SUDO_UID=uid):
                    for state in ("on", "off"):
                        (self.ok if allowed else self.refused)("feature-lock", "gpu", state)
                    self.ok("feature-lock")         # everybody may look

    def test_the_sudo_lock(self):
        put(self.root / "etc/cybertron/programs/scout.conf", "DISPLAY_NUM=10\nCDP_PORT=9310\nGEOMETRY=1440x900\nINTERNET=on\n")
        with mock.patch.object(self.gridctl, "user_entry", return_value=types.SimpleNamespace(pw_uid=1, pw_gid=1)):
            sudoers = put(self.root / "etc/sudoers.d/cybertron-program-scout", "x")
            self.assertIn("scout", self.refused("feature-lock", "sudo", "on"))
            sudoers.unlink()
            self.ok("feature-lock", "sudo", "on")
            self.assertIn("sudo is locked", self.refused("program-sudo", "scout", "on"))
            self.assertFalse(sudoers.exists())
            self.ok("program-sudo", "scout", "off")     # taking it away is always possible

    def test_policy_without_an_updater(self):
        os.unlink(self.root / TRUST / "current")
        self.assertIn("the updater is not installed", self.ok("update-policy")["reason"])
        self.assertIn("the updater is not installed", self.refused("update-apply", TAG))

    def test_arguments(self):
        for tag in ("", "v", "0.3.0", "v0.3", "v0.3.0.1", "v01.3.0", "v0.3.0\n", "\nv0.3.0", "v0.3.0 ", " v0.3.0", "V0.3.0",
                    "--help", "-v0.3.0", "v0.3.0;id", "v0.3.0 --now", "../v0.3.0", "v0.3.0/..", "$(id)", "v12345.0.0", "v0.3.0-rc1",
                    "v\u0660.\u0663.\u0660", "v\uff10.3.0", "v0.3.\u00b2", "https://example.org/v0.3.0", "latest", "v0.3.0\0"):
            for command in ("update-wait", "update-apply"):
                with self.subTest(command=command, tag=tag):
                    number, data = self.call(command, tag)
                    self.assertEqual(number, 2)
                    self.assertIn("error", data)
        for arguments in (["update-wait"], ["update-apply"], ["update-apply", TAG, TAG], ["update-apply", TAG, "--force"],
                          ["update-wait", TAG, "7200"], ["update-policy", "x"], ["update-cancel", TAG], ["update-status"]):
            self.assertEqual(self.call(*arguments)[0], 2, arguments)
        self.assertEqual((os.listdir(self.root / STATE), self.commands), ([], []))

    def test_tags_mean_the_same_to_the_updater(self):
        for tag in ("v0.3.0", "v10.20.9999", "v0.0.0", "v0.3", "v00.3.0", "v0.3.0\n", "v1.2.03", "v99999.1.1", "v1.\u0662.3"):
            try:
                release.parse_tag(tag)
                accepted = True
            except release.ReleaseError:
                accepted = False
            self.assertEqual(bool(self.gridctl.TAG_RE.fullmatch(tag)), accepted, tag)

    def test_waiting_and_cancelling(self):
        clock = mock.patch.object(self.gridctl.time, "time", return_value=1_800_000_000.0)
        with clock as now:
            data = self.ok("update-wait", TAG)
            self.assertEqual((data["state"], data["deadline"]), ("waiting", "2027-01-15T10:00:00Z"))       # two hours
            status = self.file("status.json")
            self.assertEqual((status["state"], status["tag"], status["from_version"], status["requested_at"]),
                             ("waiting", TAG, "0.2.0", "2027-01-15T08:00:00Z"))
            self.assertIn("boot", status)
            self.assertEqual((self.root / STATE / "status.json").stat().st_mode & 0o777, 0o644)
            # nobody gets more time by asking again
            self.assertIn("already waiting", self.refused("update-wait", TAG))
            self.assertIn("already waiting", self.refused("update-wait", "v0.4.0"))
            now.return_value += 2 * 3600
            self.assertIn("waited too long", self.refused("update-apply", TAG))
            self.ok("update-wait", TAG)
            self.assertEqual(self.ok("update-cancel")["state"], "cancelled")
            self.assertEqual(self.file("status.json")["state"], "cancelled")
            self.assertIn("no upgrade is waiting", self.refused("update-cancel"))
        self.assertEqual(self.commands, [])

    def test_cancelling_is_possible_after_web_upgrades_were_switched_off(self):
        self.ok("update-wait", TAG)
        self.setting("CYBERTRON_WEB_UPDATES=off")
        self.ok("update-cancel")

    def test_another_start_of_the_machine_is_noticed(self):
        put(self.root / "proc/sys/kernel/random/boot_id", "abc\n")
        put(self.root / "proc/1/stat", "1 (a) name) S " + " ".join(str(number) for number in range(1, 40)))
        first = self.gridctl.boot_mark()
        self.assertEqual(first, "abc:19")
        put(self.root / "proc/1/stat", "1 (systemd) S " + " ".join(str(number) for number in range(2, 41)))
        self.assertNotEqual(self.gridctl.boot_mark(), first)
        put(self.root / "proc/1/stat", "")
        self.assertEqual(self.gridctl.boot_mark(), "unknown")

    def test_starting(self):
        self.ok("update-apply", TAG)
        request = self.file("request.json")
        self.assertEqual((request["schema"], request["tag"]), (1, TAG))
        self.assertEqual((self.root / STATE / "request.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.commands, ["systemctl reset-failed cybertron-update.service",
                                         "systemctl start --no-block cybertron-update.service"])

    def test_starting_what_has_waited(self):
        self.ok("update-wait", TAG)
        self.assertIn("another release is waiting", self.refused("update-apply", "v0.4.0"))
        self.assertIsNone(self.file("request.json"))
        self.ok("update-apply", TAG)

    def test_a_start_that_fails(self):
        self.fail = "systemctl start"
        self.refused("update-apply", TAG)
        self.assertIsNone(self.file("request.json"))

    def test_only_one_at_a_time(self):
        for state in STATES:
            self.marker(state)
            for arguments in (["update-wait", TAG], ["update-apply", TAG], ["update-cancel"]):
                self.refused(*arguments)
        os.unlink(self.root / STATE / "in-progress.json")
        for states in ("activating\ninactive\ninactive\n", "inactive\nactive\ninactive\n", "inactive\ninactive\ndeactivating\n"):
            self.unit_states = states
            for arguments in (["update-wait", TAG], ["update-apply", TAG], ["update-cancel"]):
                self.refused(*arguments)
        self.assertEqual(self.commands, [])
        self.assertIsNone(self.file("request.json"))

    def test_the_lock(self):
        """A cancel never comes between the request and the start. The updater asks for the policy before it takes the
        lock itself, and that question must not wait for it."""
        self.assertTrue({"update-wait", "update-cancel", "update-apply", "update-web", "feature-lock"} <= self.gridctl.MUTATING)
        self.assertNotIn("update-policy", self.gridctl.MUTATING)
        lock = mock.Mock()
        lock.close.side_effect = lambda: self.commands.append("unlocked")
        with mock.patch.object(self.gridctl, "acquire_lock", return_value=lock):
            self.ok("update-apply", TAG)
        self.assertEqual(self.commands[1:], ["systemctl start --no-block cybertron-update.service", "unlocked"])

    def test_only_root_can_take_the_lock(self):
        """A lock needs no more than the right to read the file. A program that had the file of an older version open
        still has it, so that one does not count any more."""
        with open(put(self.root / "etc/cybertron/.gridctl.lock", "")) as old:
            fcntl.flock(old, fcntl.LOCK_EX)
            with self.gridctl.try_lock():
                self.assertEqual((self.root / "etc/cybertron/.lock").stat().st_mode & 0o777, 0o600)
        with self.gridctl.try_lock():
            self.assertIsNone(self.gridctl.try_lock())
        self.gridctl.try_lock().close()

    def test_cancelling_between_the_request_and_the_start(self):
        self.ok("update-wait", TAG)
        self.ok("update-apply", TAG)                    # systemd has not started the unit yet
        self.assertEqual(self.ok("update-cancel")["state"], "cancelled")
        self.assertIsNone(self.file("request.json"))    # without it the updater does nothing
        self.ok("update-wait", TAG)
        self.ok("update-apply", TAG)
        self.unit_states = "active\ninactive\ninactive\n"
        self.assertIn("already started", self.refused("update-cancel"))
        self.assertEqual(self.file("status.json")["state"], "waiting")
        # somebody started this one without waiting: it is not for the server to cancel
        self.unit_states = "inactive\ninactive\ninactive\n"
        os.unlink(self.root / STATE / "status.json")
        self.ok("update-apply", TAG)
        self.assertIn("no upgrade is waiting", self.refused("update-cancel"))
        self.assertIsNotNone(self.file("request.json"))

    def test_a_database_that_has_to_be_put_back_first(self):
        """The server waits because of this entry. A new upgrade would overwrite it."""
        text = json.dumps({"schema": 1, "state": "rollback_failed", "database": "restoring"})
        put(self.root / STATE / "status.json", text)
        for command in ("update-wait", "update-apply"):
            # not with the script of the installed version: that one may be the old one, and the database the newer
            self.assertRegex(self.refused(command, TAG), "has to be put back first.* by hand from an up-to-date folder")
        self.assertEqual((self.root / STATE / "status.json").read_text(), text)
        self.assertEqual((self.file("request.json"), self.commands), (None, []))

    def test_changes_of_programs_during_an_upgrade(self):
        changes = (["program-create", "scout", "10"], ["program-delete", "scout"], ["program-env", "scout"],
                   ["program-sudo", "scout", "on"], ["program-internet", "scout", "off"], ["program-localnet", "scout", "off"],
                   ["snapshot-create", "scout", "auto", "100"], ["snapshot-restore", "scout", "20270101-000000-0000", "100"],
                   ["secrets-adopt", "0" * 16], ["secrets-settle"], ["secrets-forget"])
        self.assertEqual({change[0] for change in changes}, self.gridctl.NOT_DURING_UPDATE)
        with mock.patch.object(self.gridctl.sys, "stdin", io.StringIO("")):
            for state in STATES + ("", "something else"):
                self.marker(state)
                for change in changes:
                    with self.subTest(state=state, change=change[0]):
                        number, data = self.call(*change)
                        refused = number == 1 and "an upgrade of Cybertron is running" in data["error"]
                        self.assertEqual(refused, state not in ("preflight", "downloading", "verifying"))
            put(self.root / STATE / "in-progress.json", "damaged")
            self.assertIn("an upgrade", self.refused("program-sudo", "scout", "on"))
            self.ok("list")
            # only the marker counts
            os.unlink(self.root / STATE / "in-progress.json")
            put(self.root / STATE / "status.json", '{"state": "installing"}')
            self.ok("program-create", "other", "11")

    def test_help(self):
        number, data = self.call("--help")
        self.assertEqual(number, 2)
        for command in ("update-policy", "update-wait <tag>", "update-cancel", "update-apply <tag>", "update-web on|off",
                        "feature-lock web-updates|gpu|sudo on|off"):
            self.assertIn("\n  " + command, data["error"])


@unittest.skipUnless(BASH, "bash not available")
@needs_ssh_keygen
class ProvisionTests(FolderCase):
    """The block "updater" of provision.sh, with the real updater. systemctl is a small script."""

    def setUp(self):
        super().setUp()
        self.key = Key(self.root)
        self.source = code_tree(self.root / "source", NEW, self.key.line)
        self.install = code_tree(self.root / "opt/cybertron", NEW, self.key.line)
        put(self.root / "bin/systemctl", '#!/bin/sh\n[ "$1" = show ] || exit 0\nfor unit; do :; done\ncd "%s/units" 2>/dev/null\n'
                                         'case "$3" in\n  Job) cat "$unit.job" 2>/dev/null || echo ;;\n'
                                         '  *) cat "$unit" 2>/dev/null || echo inactive ;;\nesac\n' % self.root, 0o755)
        (self.root / "bin/python3").symlink_to(sys.executable)
        (self.root / "etc/systemd/system").mkdir(parents=True)
        for folder in ("usr", "usr/local", "usr/local/lib"):
            (self.root / folder).mkdir()

    def run_block(self, body, key="", **environment):
        script = "\n".join([
            "set -Eeuo pipefail", 'log() { printf "LOG %s\\n" "$*"; }', 'warn() { printf "WARN %s\\n" "$*" >&2; }',
            'die() { printf "DIE %s\\n" "$*" >&2; exit 1; }', "trap 'echo TRAP >&2' ERR",
            'SRC_DIR="%s"; INSTALL_DIR="%s"; OPT_REPLACE_KEY="%s"' % (self.source, self.install, key), block("updater"),
            'TRUST_DIR="%s$TRUST_DIR"; UPDATE_DIR="%s$UPDATE_DIR"' % (self.root, self.root), body, "echo END"])
        return subprocess.run([BASH, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
                              env={"PATH": "%s:/usr/bin:/bin" % (self.root / "bin"), "DRY_RUN": "1",
                                   "CYBERTRON_UPDATE_ROOT": str(self.root), **environment})

    def good(self, *given, **options):
        done = self.run_block(*given, **options)
        self.assertEqual((done.returncode, "END" in done.stdout), (0, True), done.stderr)
        self.assertNotIn("TRAP", done.stderr)
        return done

    def dies(self, *given, **options):
        done = self.run_block(*given, **options)
        self.assertEqual((done.returncode, "END" in done.stdout, "DIE " in done.stderr), (1, False, True), done.stderr)
        return done.stderr

    def signers(self):
        return (self.root / TRUST / "current/release-signers").read_text()

    def other_keys(self):
        other = Key(self.root, "other")
        for tree in (self.source, self.install):
            put(tree / "vm/release-signers", other.line)
        return other

    # --- the guard ---

    def test_not_while_an_upgrade_is_running(self):
        for unit in UNITS:
            for state in ("active", "activating", "deactivating", "reloading"):
                put(self.root / "units" / unit, state + "\n")
                before = picture(self.root, "opt", "etc", "usr", "var")
                self.assertIn("is running right now (%s)" % unit, self.dies("update_guard"))
                self.assertEqual(picture(self.root, "opt", "etc", "usr", "var"), before)
                self.good("update_guard", CYBERTRON_UPDATE_RUN="1")     # it is the upgrade itself
            for state in ("inactive", "failed", ""):
                put(self.root / "units" / unit, state + "\n")
                self.good("update_guard")

    def test_not_while_a_recovery_waits_for_its_turn(self):
        """Early in a start of the machine these units are "inactive", and would soon undo this installation."""
        for unit in UNITS[1:]:
            put(self.root / "units" / (unit + ".job"), "123\n")
            self.good("update_guard")                   # at every start, also when there is nothing to recover
            self.interrupted(state="installing")
            before = picture(self.root, "opt", "etc", "usr", "var")
            self.assertIn("about to be put in order (%s)" % unit, self.dies("update_guard"))
            self.assertEqual(picture(self.root, "opt", "etc", "usr", "var"), before)
            self.good("update_guard", CYBERTRON_UPDATE_RUN="1")
            put(self.root / "units" / (unit + ".job"), "\n")
            self.good("update_guard")                   # it has given up: repairing this by hand is right
            os.unlink(self.root / STATE / "in-progress.json")

    def test_without_systemd(self):
        put(self.root / "bin/systemctl", "#!/bin/sh\nexit 1\n", 0o755)
        self.good("update_guard")

    def test_keys_that_were_not_named(self):
        other = Key(self.root, "other")
        for given in (other.fingerprint, self.key.fingerprint + "," + other.fingerprint, self.key.fingerprint[:-1] + "x"):
            message = self.dies("update_guard", key=given)
            self.assertIn(self.key.fingerprint, message)
            self.assertIn("were not replaced. Nothing was changed.", message)
        self.good("update_guard", key=self.key.fingerprint)
        for tree in (self.source, self.install):
            put(tree / "vm/release-signers", self.key.line + other.line)
        self.dies("update_guard", key=self.key.fingerprint)             # one of two
        for given in ((self.key, other), (other, self.key)):
            self.good("update_guard", key=",".join(key.fingerprint for key in given))

    # --- the trust root ---

    def test_it_is_installed_when_there_is_none(self):
        done = self.good("update_begin; update_end")
        self.assertIn(self.key.fingerprint, done.stdout)
        self.assertEqual((os.readlink(self.root / TRUST / "current"), self.signers()), (NEW, self.key.line))
        for name, source in (("cybertron-update", "vm/cybertron-update"), ("release.py", "common/cybertron_common/release.py")):
            self.assertEqual((self.root / TRUST / NEW / name).read_bytes(), (self.install / source).read_bytes())
        for unit in UNITS:
            self.assertEqual((self.root / "etc/systemd/system" / unit).read_text(), (REPO / "vm/systemd" / unit).read_text())
        self.assertEqual((self.root / TRUST / NEW / "cybertron-update").stat().st_mode & 0o777, 0o755)

    def test_an_installed_one_is_never_replaced_by_itself(self):
        """Otherwise a folder from anywhere would decide which releases this machine accepts."""
        self.good("update_end")
        before = picture(self.root, TRUST)
        other = self.other_keys()
        put(self.install / "vm/cybertron-update", "#!/usr/bin/python3\n" + UPDATER.read_text() + "\n# newer\n", 0o755)
        done = self.good("update_end")
        for text in ("other release keys than this machine", self.key.fingerprint, "--replace-release-key " + other.fingerprint):
            self.assertIn(text, done.stderr)
        self.assertEqual(picture(self.root, TRUST), before)
        # the same keys, and only a newer updater: not replaced either, and nothing to say
        put(self.install / "vm/release-signers", self.key.line)
        self.assertEqual(self.good("update_end").stderr.count("WARNING"), 0)
        self.assertEqual(picture(self.root, TRUST), before)

    def test_it_is_replaced_on_request(self):
        self.good("update_end")
        other = self.other_keys()
        self.good("update_guard; update_end", key=other.fingerprint)
        self.assertEqual(self.signers(), other.line)
        self.assertEqual(os.readlink(self.root / TRUST / "current"), NEW + "+2")       # the same version once more
        self.assertEqual(os.readlink(self.root / TRUST / "previous"), NEW)

    def test_keys_that_change_after_they_were_checked(self):
        """The folder is read twice, with the whole installation in between."""
        self.good("update_end")
        other = self.other_keys()
        put(self.install / "vm/release-signers", Key(self.root, "third").line)
        done = self.good("update_guard; update_end", key=other.fingerprint)
        self.assertIn("does not name the keys of this folder", done.stderr)
        self.assertIn("WARN the updater was not installed", done.stderr)
        self.assertEqual(self.signers(), self.key.line)

    def test_an_installed_list_without_a_key(self):
        """As good as none: nothing is trusted so far."""
        self.good("update_end")
        put(self.root / TRUST / "current/release-signers", "# none\n")
        self.good("update_end")
        self.assertEqual(self.signers(), self.key.line)

    def test_damaged_keys_can_be_replaced(self):
        self.good("update_end")
        put(self.root / TRUST / NEW / "release-signers", "damaged")
        self.assertIn("WARN the updater was not installed", self.good("update_end").stderr)
        self.good("update_guard; update_end", key=self.key.fingerprint)
        self.assertEqual(self.signers(), self.key.line)

    def test_a_build_without_a_key(self):
        """Installing an empty list would pin it: a later folder with the real key would not replace it."""
        put(self.install / "vm/release-signers", "# no key yet\n")
        self.good("update_end")
        self.assertFalse((self.root / TRUST).exists())
        put(self.install / "vm/release-signers", self.key.line)
        self.good("update_end")
        self.assertEqual(self.signers(), self.key.line)

    def test_a_missing_unit_comes_back(self):
        self.good("update_end")
        os.unlink(self.root / "etc/systemd/system" / UNITS[1])
        self.good("update_end")
        self.assertTrue((self.root / "etc/systemd/system" / UNITS[1]).exists())

    def test_everything_else_works_without_it(self):
        os.unlink(self.install / "common/cybertron_common/release.py")
        self.assertIn("WARN the updater was not installed", self.good("update_end").stderr)

    # --- an interrupted upgrade ---

    def interrupted(self, **marker):
        put(self.root / STATE / "status.json", json.dumps({"schema": 1, "state": marker["state"]}))
        put(self.root / STATE / "in-progress.json", json.dumps({"schema": 1, "warnings": [], "inodes": {}, **marker}), 0o600)
        (self.root / "var/lib/cybertron").mkdir(exist_ok=True)

    def test_the_record_of_an_interrupted_upgrade_ends(self):
        self.interrupted(state="checking")
        self.good("update_begin; update_end")
        self.assertFalse((self.root / STATE / "in-progress.json").exists())
        status = json.loads((self.root / STATE / "status.json").read_text())
        self.assertEqual(status["state"], "failed")
        self.assertIn("then installed by hand", status["message"])

    def test_a_damaged_updater_does_not_keep_anybody_from_repairing(self):
        """The one of the folder does its work then."""
        for name, text in (("release.py", None), ("release.py", "raise SystemExit(1)\n"), ("cybertron-update", "x = (\n"),
                           ("release-signers", "damaged")):
            with self.subTest(name=name, text=text):
                shutil.rmtree(self.root / TRUST, True)
                self.good("update_end")
                path = self.root / TRUST / "current" / name
                os.unlink(path) if text is None else put(path, text)
                self.interrupted(state="checking")
                self.good("update_begin; update_end")
                self.assertFalse((self.root / STATE / "in-progress.json").exists())
                self.assertEqual(json.loads((self.root / STATE / "status.json").read_text())["state"], "failed")

    def test_the_updater_of_the_folder_can_be_read_by_the_server(self):
        """Its work on the database runs as the user cybertron. The installers unpack the folder where only root can read
        it, so a copy is used, and nothing is left of that."""
        os.unlink(self.root / "bin/python3")
        put(self.root / "bin/python3", '#!/bin/sh\ncase "$2 $3" in *--self-check) ;; *) echo "$2 $3" >> "%s/calls"\n'
                                       '  ls -ld "$(dirname "$2")" "$2" "$(dirname "$2")/release.py" >> "%s/modes" ;;\nesac\n'
                                       'exec "%s" "$@"\n' % (self.root, self.root, sys.executable), 0o755)
        self.interrupted(state="checking")
        self.good("update_begin; updater manual-end")
        calls = [line.split() for line in (self.root / "calls").read_text().splitlines()]
        self.assertEqual([command for _, command in calls], ["manual-begin", "manual-end"])
        for script, _ in calls:
            self.assertRegex(script, r"^/tmp/cybertron-update\.[A-Za-z0-9]{8}/cybertron-update$")
            self.assertFalse(os.path.exists(os.path.dirname(script)))
        modes = [line[:10] for line in (self.root / "modes").read_text().splitlines()]
        self.assertEqual(sorted(modes), sorted(["drwxr-xr-x", "-rw-r--r--", "-rw-r--r--"] * 2))
        self.assertFalse((self.root / STATE / "in-progress.json").exists())
        # the exit code is the one of the updater, and the folder goes then too
        self.assertIn("TRAP", self.run_block("updater nonsense").stderr)
        self.assertEqual(self.run_block("updater nonsense || exit 7").returncode, 7)
        last = (self.root / "calls").read_text().splitlines()[-1].split()[0]
        self.assertFalse(os.path.exists(os.path.dirname(last)))
        os.unlink(self.source / "common/cybertron_common/release.py")
        self.assertEqual(self.run_block("updater manual-begin || exit 7").returncode, 7)

    def test_a_database_that_is_lost_stops_the_installation(self):
        self.interrupted(state="rolling_back", inodes={"install": 1, "previous": 2, "snapshot": 3})
        message = self.dies("update_begin")
        self.assertIn("could not be put back in place", message)
        self.assertIn("first put another copy in place: delete grid.db-wal", message)
        self.assertTrue((self.root / STATE / "in-progress.json").exists())

    def test_a_record_that_cannot_be_closed(self):
        """The next start of the machine would go back to the database from before the upgrade. So this installation has
        failed, and the server is off: nobody works for weeks with something that is going to disappear."""
        put(self.root / "bin/systemctl", '#!/bin/sh\necho "$*" >> "%s/calls"\n' % self.root, 0o755)
        self.interrupted(state="checking")
        os.unlink(self.root / STATE / "status.json")
        put(self.root / STATE / "status.json/in-the-way", "")           # it cannot be written
        message = self.dies("update_end")
        for text in ("will undo this installation", "would be lost", "Run this again"):
            self.assertIn(text, message)
        self.assertIn("stop cybertron.service", (self.root / "calls").read_text().splitlines())
        self.assertTrue((self.root / STATE / "in-progress.json").exists())
        shutil.rmtree(self.root / STATE / "status.json")
        put(self.root / STATE / "status.json", "{}")
        self.good("update_end")
        self.assertFalse((self.root / STATE / "in-progress.json").exists())

    def test_nothing_of_this_for_the_updater(self):
        self.interrupted(state="installing")
        before = picture(self.root, "usr", "var", "etc")
        self.good("update_guard; update_begin; update_end", key="SHA256:" + "x" * 43, CYBERTRON_UPDATE_RUN="1")
        self.assertEqual(picture(self.root, "usr", "var", "etc"), before)


class ProvisionTextTests(unittest.TestCase):
    """Where the parts are in provision.sh, and the rest of it that cannot run here."""

    @classmethod
    def setUpClass(cls):
        text = PROVISION.read_text()
        cls.text, cls.code = text, code(PROVISION)
        cls.main = text[text.index("# <<< updater\n"):]
        start = text.index("do_uninstall() {")
        cls.uninstall = text[start:text.index("\n}\n", start)]

    def assert_order(self, text, *parts):
        places = [text.index(part) for part in parts]
        self.assertEqual(places, sorted(places), parts)

    def test_order(self):
        self.assert_order(self.main, 'if [ "$OPT_UNINSTALL" -eq 1 ]; then', "\ndowngrade_guard\n", "\nupdate_guard\n",
                          "\nlayout_mark\n", "\nupdate_begin\n", "# 1. packages", 'mv "$INSTALL_DIR" "$old"',
                          'rm -f "$ETC_DIR/.gridctl.lock"', "systemctl restart cybertron-firewall.service", "\nupdate_end\n",
                          "systemctl try-restart 'cybertron-programd@*.service'", "systemctl restart cybertron.service", "# 5. report")
        self.assertNotIn("restart cybertron.service", self.main[:self.main.index("\nupdate_end\n")])
        for name in ("update_guard", "update_begin", "update_end"):
            self.assertEqual(len(re.findall(r"^%s$" % name, self.text, re.M)), 1)
        # nothing is written between the first line that runs and the guard
        before = self.main[self.main.index("\nlayout_guard\n"):self.main.index("\nupdate_guard\n")]
        self.assertEqual([line for line in before.splitlines() if line and not line.startswith("#")],
                         ["layout_guard", "downgrade_guard"])

    def test_uninstall(self):
        self.assert_order(self.uninstall, "for unit in $UPDATE_UNITS; do systemctl disable --now", 'rm -rf "$UPDATE_DIR"',
                          "program-delete", "'cybertron-programd@.service' $UPDATE_UNITS; do", '"$INSTALL_DIR.prev"')
        for path in ('"$INSTALL_DIR.prev.tmp"', '"$INSTALL_DIR.failed"', '"$INSTALL_DIR.reserve"', '"$TRUST_DIR"',
                     '"$INSTALL_DIR".new.[0-9]*', '"$INSTALL_DIR".old.[0-9]*'):
            self.assertIn(path, self.uninstall)
        updater = load_updater(Path("/nowhere"))
        found = {path for name in ("PREVIOUS", "PREVIOUS_NEW", "REPLACED") for path in [getattr(updater, name)]}
        found.add(updater.RESERVE_FILES["/opt"])
        self.assertEqual({path.replace("/opt/cybertron", '"$INSTALL_DIR') + '"' for path in found},
                         set(re.findall(r'"\$INSTALL_DIR\.[a-z.]+"', self.uninstall)))
        self.assertIn("TRUST_DIR=%s\n" % updater.TRUST, self.text)
        self.assertIn("UPDATE_DIR=%s\n" % updater.STATE, self.text)
        self.assertIn('UPDATE_UNITS="%s"\n' % " ".join(updater.UNITS), self.text)

    def test_what_the_updater_needs(self):
        packages = re.search(r"^PKGS_BASE=\(\n(.*?)^\)", self.text, re.S | re.M).group(1).split()
        self.assertIn("openssh-client", packages)
        self.assertRegex(self.code, r"-o -name 'cybertron-update' ")
        self.assertRegex(self.code, r'chmod 0755 [^\n]*"\$INSTALL_DIR/vm/cybertron-update"')

    def test_nobody_else_can_change_the_code_while_it_is_installed(self):
        """A shared folder can have files that everybody may write. Their modes are not taken over, not even for a moment."""
        self.assertIn('| tar -C "$staging" --no-same-owner --no-same-permissions -xf -', self.code)
        self.assert_order(self.code, "\numask 022\n", 'tar -C "$staging"')

    @unittest.skipUnless(BASH, "bash not available")
    def test_its_messages_are_understood(self):
        """The real ones, with their colours: the updater takes the status and the reason of a failure from them."""
        functions = re.search(r"^log\(\)  \{.*?^trap 'on_err [^\n]*\n", self.text, re.S | re.M).group(0)
        with tempfile.TemporaryDirectory(prefix="ct-messages-") as folder:
            module = load_updater(Path(folder))
            (Path(folder) / STATE).mkdir(parents=True)
            for end, reason, told, details in (
                    ('die "no network"', "no network", "The installation failed: no network.", r"\A\Z"),
                    ("false", "provisioning failed at line", "The installation failed.", r"\Aprovisioning failed at line \d+ \(exit 1\): false\Z")):
                script = "set -Eeuo pipefail\n%slog \"installing\"\necho other output\nwarn \"be careful\"\n%s\n" % (functions, end)
                done = subprocess.run([BASH, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                self.assertEqual(done.returncode, 1)
                self.assertIn("\x1b[", done.stdout)
                updater = module.Updater(module.Machine())
                updater.marker = {}
                for line in done.stdout.splitlines():
                    updater.provision_line(line)
                self.assertEqual(updater.marker["warnings"], ["be careful"])
                self.assertTrue(updater.last_error.startswith(reason), updater.last_error)
                self.assertEqual(updater.status["lines"][:2], ["[cybertron] installing", "[cybertron] WARNING: be careful"])
                self.assertEqual(len(updater.status["lines"]), 3)
                # and what becomes of them in the result: the command that failed is a detail
                with mock.patch.object(updater.machine, "stream", lambda command, seconds, line, beat: [
                        line(text) for text in done.stdout.splitlines()] and 1):
                    self.assertEqual(updater.provision(Path("provision.sh"), [], 60), told)
                self.assertRegex("\n".join(updater.marker.get("details", [])), details)

    @unittest.skipUnless(BASH, "bash not available")
    def test_root_does_not_follow_links_of_the_server(self):
        """The server owns /var/lib/cybertron. With an upgrade it decides when this runs, too."""
        script = 'DATA_DIR=/data\ninstall() { echo "root: $*"; }\nrunuser() { echo "$*"; }\nwarn() { echo "WARN $*"; }\n'
        done = subprocess.run([BASH, "-c", script + block("data_folders")], stdout=subprocess.PIPE, text=True)
        self.assertEqual(done.stdout.splitlines(), [
            "root: -d -m 0750 -o cybertron -g cybertron /data",
            "-u cybertron -- install -d -m 0750 /data/brain /data/brain/shared /data/programs"])
        self.assertEqual(re.findall(r"^[^#\n]*\$DATA_DIR/(?!grid\.db).*$", self.code.replace(
            "\n".join(line for line in block("data_folders").splitlines() if not line.startswith("#")), ""), re.M), [])

    @unittest.skipUnless(BASH, "bash not available")
    def test_the_browser_test_does_not_follow_links_either(self):
        with tempfile.TemporaryDirectory(prefix="ct-browser-") as folder:
            secret = put(Path(folder) / "secret", "only for root\n")
            script = "\n".join([
                'log() { echo "LOG $*"; }', 'warn() { echo "WARN $*"; }', "chown() { :; }", "timeout() { :; }",
                "runuser() {", '    for word; do case "$word" in HOME=*) dir="${word#HOME=}" ;; esac; done',
                '    for name in stderr errors; do ln -s "%s" "$dir/$name"; done' % secret,
                '    echo "$dir" > "%s/dir"; echo "a problem" >&2; return 1' % folder, "}",
                block("browser_sandbox_selftest"), "browser_sandbox_selftest /usr/bin/browser"])
            done = subprocess.run([BASH, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(done.stdout, "WARN the browser self-test failed (exit 1): a problem \n")
            self.assertEqual(secret.read_text(), "only for root\n")
            self.assertFalse(os.path.exists((Path(folder) / "dir").read_text().strip()))

    @unittest.skipUnless(BASH, "bash not available")
    def test_options(self):
        def run(*arguments):
            return subprocess.run([BASH, str(PROVISION), *arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        finger = "SHA256:" + "aB3+/" * 8 + "xyz"
        for option, values in (("--web-updates", ("", "yes", "ON", "on off", "on\n", "1")),
                               ("--replace-release-key", ("", "x", finger[:-1], finger + "x", finger + ",", "," + finger,
                                                          finger + " " + finger, finger + "\n", finger.replace("SHA256", "MD5")))):
            for value in values:
                for arguments in ((option, value), (option + "=" + value,)):
                    with self.subTest(arguments):
                        done = run(*arguments)
                        self.assertEqual(done.returncode, 1)
                        self.assertIn(option, done.stderr)
            self.assertIn(option + " needs a value", run(option).stderr)
            self.assertIn(option, run("--help").stdout)
        if os.geteuid() != 0:
            for arguments in (("--web-updates", "on"), ("--web-updates=off",), ("--replace-release-key", finger),
                              ("--replace-release-key=%s,%s" % (finger, finger),)):
                self.assertIn("run as root", run(*arguments).stderr)


class UnitFileTests(unittest.TestCase):
    def read(self, name):
        return [line for line in (REPO / "vm/systemd" / name).read_text().splitlines() if line and not line.startswith("#")]

    def words(self, name, key):
        return [word for line in self.read(name) if line.startswith(key + "=") for word in line.partition("=")[2].split()]

    def test_what_they_run(self):
        for name, command in zip(UNITS, ("upgrade", "recover-boot", "recover")):
            self.assertEqual([line for line in self.read(name) if line.startswith("Exec")],
                             ["ExecStart=/usr/bin/python3 -I /usr/local/lib/cybertron-update/current/cybertron-update " + command])
            self.assertEqual(self.words(name, "User") + self.words(name, "Environment"), [])

    def test_the_upgrade_is_only_started_on_request(self):
        self.assertNotIn("[Install]", self.read(UNITS[0]))
        self.assertEqual(self.words(UNITS[0], "OnFailure"), [UNITS[2]])
        self.assertEqual(self.words(UNITS[0], "Type"), ["exec"])

    def test_the_order_at_boot(self):
        """The old provision.sh restarts the server. In a unit that the server waits for, that would never end."""
        for name in UNITS[1:]:
            self.assertEqual(self.words(name, "ConditionPathExists"), ["/var/lib/cybertron-update/in-progress.json"])
            self.assertEqual(self.words(name, "WantedBy"), ["multi-user.target"])
        self.assertEqual(self.words(UNITS[1], "Type"), ["oneshot"])     # so what comes after it waits until it has ended
        self.assertEqual(set(self.words(UNITS[1], "Before")),
                         {"cybertron-firewall.service", "cybertron.service", "cybertron-firewall-check.service"})
        # Only services: they all come after basic.target. A timer or a socket may have to be there before that.
        self.assertEqual([word for name in UNITS for key in ("Before", "After") for word in self.words(name, key)
                          if not word.endswith(".service")], [])
        self.assertEqual(self.words(UNITS[1], "After"), [])
        self.assertEqual(self.words(UNITS[2], "Before"), [])
        self.assertEqual(set(self.words(UNITS[2], "After")), {UNITS[1], "cybertron-firewall.service", "cybertron.service"})
        self.assertIn("cybertron-firewall.service", self.words("cybertron-desktop@.service", "After"))
        self.assertEqual(set(self.words(UNITS[1], "RequiresMountsFor")),
                         {"/var/lib/cybertron-update", "/var/lib/cybertron", "/opt", "/usr/local/lib"})

    def test_nothing_else_depends_on_them(self):
        """A failed recovery must not keep the server from starting: it decides that by itself."""
        for path in (REPO / "vm/systemd").glob("*"):
            if path.name not in UNITS:
                self.assertNotIn("cybertron-update", path.read_text(), path.name)
        for name in UNITS:
            for key in ("RequiredBy", "Requires", "BindsTo", "PartOf", "Conflicts"):
                self.assertEqual(self.words(name, key), [], name)


class TableTests(FolderCase):
    """Lists in the updater that have to match provision.sh and gridctl."""

    def setUp(self):
        super().setUp()
        self.module = load_updater(self.root)

    def test_every_option_of_provision_is_decided(self):
        loop = re.search(r"^while \[ \$# -gt 0 \]; do\n(.*?)^done\n", PROVISION.read_text(), re.S | re.M).group(1)
        options = set(re.findall(r"^\s+(?:-h\|)?(--[a-z-]+)(?:\||\))", loop, re.M))
        self.assertGreater(len(options), 15)
        self.assertEqual(options, set(self.module.PROVISION_OPTIONS))

    def test_browser(self):
        chrome, chromium, other = self.module.BROWSERS
        custom = "/opt/browser/run"
        for recorded, installed, architecture, expected in (
                (chrome, {chrome}, "amd64", "chrome"),
                (chrome, {chrome, chromium}, "amd64", "chrome"),
                (chrome, {chrome}, "arm64", "none"),                # "chrome" would install Chromium there
                (chromium, {chromium}, "amd64", "chromium"),
                (chromium, {chromium}, "arm64", "chromium"),
                (chromium, {chrome, chromium}, "amd64", "chromium"),
                (other, {other}, "amd64", "none"),                  # found by itself, and nothing else is installed
                (other, {other, chrome}, "amd64", None),
                (custom, {custom}, "amd64", "none"),
                (custom, {custom, chromium}, "amd64", None),
                (custom, {custom, chrome}, "arm64", None),
                # the recorded one is gone: as after a run by hand
                (custom, {chromium}, "amd64", "chromium"),
                (chrome, {chromium}, "amd64", "chromium"),
                (chromium, {chrome}, "amd64", "chrome"),
                (chromium, {other}, "amd64", "none"),
                (chromium, set(), "amd64", "none"),                 # an upgrade does not bring a browser back
                ("", set(), "amd64", "none"),
                ("", {chrome}, "amd64", "chrome"),
                ("", {chromium}, "arm64", "chromium")):
            with self.subTest(recorded=recorded, installed=installed, architecture=architecture):
                if expected:
                    self.assertEqual(self.module.browser_option(recorded, architecture, installed.__contains__), expected)
                else:
                    with self.assertRaisesRegex(self.module.Stop, "Upgrade by hand"):
                        self.module.browser_option(recorded, architecture, installed.__contains__)

    def test_browser_paths_are_those_of_provision(self):
        found = re.findall(r"/usr/bin/(?:google-chrome-stable|chromium-browser|chromium)\b", code(PROVISION))
        self.assertEqual(set(found), set(self.module.BROWSERS))

    def test_space(self):
        mib, space = self.module.MIB, self.module.Space
        needs = {"/opt": 1000 * mib, "/data": 500 * mib}
        both = (1000 + 500 + 32) * 1.1 + 256
        opt, data = (1000 + 32) * 1.1 + 256, (500 + 32) * 1.1 + 256

        def problem(disks, files=100):
            return self.module.space_problem(needs, files, disks.__getitem__)

        one = lambda free, inodes=None: {path: space(1, int(free * mib), inodes) for path in needs}
        self.assertEqual(problem(one(both + 1)), "")
        self.assertRegex(problem(one(both - 1)), "for /opt and /data: the upgrade needs 1942 MB")
        two = lambda first, second: {"/opt": space(1, int(first * mib), None), "/data": space(2, int(second * mib), None)}
        self.assertEqual(problem(two(opt + 1, data + 1)), "")
        self.assertRegex(problem(two(opt - 1, 1 << 30)), "for /opt: ")
        self.assertRegex(problem(two(1 << 30, data - 1)), "for /data: ")
        self.assertEqual(problem(one(1 << 30, 100)), "")
        self.assertRegex(problem(one(1 << 30, 99)), "99 more files only")
        self.assertEqual(problem({"/opt": space(1, 1 << 50, None), "/data": space(2, 1 << 50, 1)}), "")     # few files there

    def test_files_left_alone(self):
        for name, alone in (
                ("cybertron-program-scout", True), ("cybertron-desktop@scout.service", True), ("cybertron-programd@a-b.service", True),
                ("cybertron-update.service", True), ("cybertron-update-boot.service", True), ("cybertron-update-recover.service", True),
                ("cybertron-desktop@.service", False), ("cybertron-programd@.service", False), ("cybertron.service", False),
                ("cybertron", False), ("cybertron-firewall-check.timer", False), ("50-cybertron.conf", False),
                ("cybertron-update.conf", False), ("cybertron-updates.service", False)):
            self.assertEqual(bool(self.module.LEFT_ALONE_RE.fullmatch(name)), alone, name)

    # Every path below /etc, /usr and /var that one of the two root scripts names, when a rollback does not put it back.
    # Folders are made and not filled by the lines that name them alone.
    READ_ONLY = {
        "/etc/os-release", "/etc/passwd", "/etc/resolv.conf", "/usr/local/bin", "/usr/local/sbin", "/usr/share/novnc/core/rfb.js", "/etc/cybertron",
        "/etc/systemd/system", "/etc/systemd/system/systemd-resolved.service.d", "/etc/apparmor.d", "/etc/polkit-1/rules.d",
        "/etc/ssh/sshd_config.d", "/etc/binfmt.d", "/etc/opt/chrome/policies/managed", "/etc/chromium/policies/managed",
        "/etc/systemd/system/$unit",                # the files of vm/systemd, see below
        "/etc/cybertron/setup-token.new",           # renamed to setup-token at once
    }
    LEFT_ALONE = {
        "the apt sources and the Chromium pin: without the pin, other packages could come from the PPA": (
            "/etc/apt/",  "/usr/share/keyrings/", "/var/lib/apt", "/var/cache/apt"),
        "per program, or built again from that by the old gridctl": (
            "/etc/cybertron/programs", "/etc/sudoers.d/cybertron-program-", "/etc/cybertron/masked-user-managers",
            "/etc/systemd/system/user@", "/etc/cron.deny", "/etc/at.deny", "/etc/dbus-1/system.d/", "/var/lib/cybertron-tmp",
            "/var/lib/systemd/linger", "/var/spool/cron/crontabs"),
        "what was seen on this machine: every installation tries it again": ("/etc/cybertron/program-devices.json",),
        "the key that opens the stored secrets. It is only ever made or retired, and not during an upgrade": ("/etc/cybertron/secrets",),
        "no settings in it": ("/etc/cybertron/.lock", "/etc/cybertron/.gridctl.lock", "/etc/cybertron/.storage-usage.lock"),
        "switched off or locked during an upgrade, that has to stay so after a rollback": (
            "/etc/cybertron/web-updates", "/etc/cybertron/lock-"),
        "the data of the grid, and the updater itself": ("/var/lib/cybertron", "/usr/local/lib/cybertron-update"),
    }

    def test_every_system_path_is_decided(self):
        """A new file that provision.sh or gridctl writes has to be in the backup of the updater, or here."""
        known = set(self.module.SYSTEM_FILES)
        alone = tuple(path for paths_ in self.LEFT_ALONE.values() for path in paths_)
        undecided = set()
        for script in (PROVISION, GRIDCTL):
            text = code(script).replace("$ETC_DIR", "/etc/cybertron").replace("${ETC_DIR}", "/etc/cybertron")
            for path in re.findall(r"""(?<![\w./}$-])/(?:etc|usr/(?:local|share)|var)/[^\s"'`;:,)(|<>&\\]*""", text):
                path = path.rstrip("/.")
                folder, name = os.path.split(path)
                ours = folder in self.module.SYSTEM_FOLDERS and "cybertron" in name
                dropin = re.fullmatch(r"/etc/systemd/system/[^/]+\.(?:d|wants|requires)/[^/]*cybertron[^/]*", path)
                if not (path in known or ours or dropin or path in self.READ_ONLY or path.startswith(alone)):
                    undecided.add(path)
        self.assertEqual(undecided, set())
        for path in (REPO / "vm/systemd").iterdir():
            self.assertIn("cybertron", path.name)


@needs_ssh_keygen
class CommandLineTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.key = Key(self.root)
        self.tree = code_tree(self.root / "tree", NEW, self.key.line)

    def run_it(self, *arguments, script=None, dry=True):
        environment = {key: value for key, value in os.environ.items() if key not in ("DRY_RUN", "CYBERTRON_UPDATE_ROOT")}
        environment["CYBERTRON_UPDATE_ROOT"] = str(self.root)
        if dry:
            environment["DRY_RUN"] = "1"
        return subprocess.run([sys.executable, "-I", str(script or self.tree / "vm/cybertron-update"), *arguments],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment, timeout=60)

    def test_unknown_commands(self):
        for arguments in ([], ["update"], ["--help"], ["upgrade-now"], ["upgrade", "v0.3.0"], ["recover", "--force"],
                          ["trust-install", "--replace"], ["trust-install", "--force", "x"], ["trust-install", "x"]):
            self.assertEqual(self.run_it(*arguments).returncode, 2, arguments)
        self.assertFalse((self.root / "var").exists() or (self.root / "usr").exists())

    @unittest.skipIf(os.geteuid() == 0, "running as root")
    def test_only_root(self):
        """And the other root counts only together with DRY_RUN."""
        for command in ("upgrade", "recover", "recover-boot", "manual-begin", "manual-end", "trust-install"):
            done = self.run_it(command, dry=False)
            self.assertEqual((done.returncode, done.stderr), (1, "cybertron-update must run as root\n"))
        self.assertFalse((self.root / "var").exists())

    def test_nothing_to_do(self):
        for command in ("recover", "recover-boot", "manual-begin", "manual-end"):
            self.assertEqual(self.run_it(command).returncode, 0)
        self.assertEqual(self.run_it("upgrade").returncode, 1)          # no request

    def test_trust_check(self):
        self.assertEqual(self.run_it("trust-check", self.key.fingerprint).returncode, 0)
        done = self.run_it("trust-check", "SHA256:" + "x" * 43)
        self.assertEqual(done.returncode, 1)
        self.assertIn(self.key.fingerprint, done.stderr)

    def test_self_check(self):
        self.run_it("trust-install")
        current = self.root / TRUST / "current"
        good = (current / "release-signers").read_text()
        self.assertEqual(self.run_it("--self-check", script=current / "cybertron-update").returncode, 0)
        put(current / "release-signers", "# none\n")
        self.assertIn("has no release key", self.run_it("--self-check", script=current / "cybertron-update").stderr)
        put(current / "release-signers", good)
        put(current / "units" / UNITS[2], "[Service]\n")
        self.assertIn("is damaged", self.run_it("--self-check", script=current / "cybertron-update").stderr)
        os.unlink(current / "release.py")
        self.assertNotEqual(self.run_it("--self-check", script=current / "cybertron-update").returncode, 0)

    def test_a_damaged_updater_with_the_same_keys_is_replaced(self):
        """It could not install the next release, and nobody would notice before that."""
        module, test = load_updater(self.root), self

        class Machine(module.Machine):
            def run(self, command, seconds=120):
                if command[-1] != "--self-check":
                    return 0, ""
                done = test.run_it("--self-check", script=command[-2])
                return done.returncode, done.stderr

        def install():
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as problems:
                self.assertEqual(module.trust_install(Machine()), 0)
            return problems.getvalue()

        current = self.root / TRUST / "current"
        (self.root / "etc/systemd/system").mkdir(parents=True)
        with mock.patch.object(module, "HERE", self.tree / "vm"):
            self.assertEqual(install(), "")
            for name, text in (("release.py", "raise SystemExit(1)\n"), ("cybertron-update", "x = (\n"), ("units/" + UNITS[1], "[Service]\n")):
                with self.subTest(name):
                    good = (current / name).read_bytes()
                    put(current / name, text)
                    self.assertIn("is damaged and will be replaced", install())
                    self.assertEqual(((current / name).read_bytes(), (current / "release-signers").read_text()), (good, self.key.line))
                    self.assertEqual(install(), "")
            # with other keys in the folder only its owner can decide
            put(self.tree / "vm/release-signers", Key(self.root, "other").line)
            put(current / "release.py", "raise SystemExit(1)\n")
            before = picture(self.root, TRUST)
            self.assertIn("other release keys than this machine", install())
            self.assertEqual(picture(self.root, TRUST), before)

    def test_nothing_is_written_next_to_it(self):
        self.run_it("trust-install")
        before = picture(self.root, TRUST)
        self.run_it("--self-check", script=self.root / TRUST / "current/cybertron-update")
        self.assertEqual(picture(self.root, TRUST), before)

    def test_only_one_at_a_time(self):
        module = load_updater(self.root)
        with module.only_one(), mock.patch.object(module.time, "sleep") as wait:
            with self.assertRaisesRegex(module.Stop, "Another updater is running"), module.only_one():
                pass
            self.assertGreater(wait.call_count, 100)

    def test_only_root_can_take_the_locks(self):
        """A lock needs no more than the right to read the file, and with it a program could stop every recovery."""
        module = load_updater(self.root)
        for name, use in ((STATE + ".lock", module.only_one), ("etc/cybertron/.lock", module.Updater(module.Machine()).gridctl_lock)):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with use():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, name)

    def test_the_lock_of_gridctl_is_the_same_file(self):
        module = load_updater(self.root)
        gridctl = load_script(GRIDCTL, "gridctl_lock_test", GRIDCTL_ROOT=str(self.root))
        (self.root / "etc/cybertron").mkdir(parents=True)
        with module.Updater(module.Machine()).gridctl_lock():
            self.assertIsNone(gridctl.try_lock())
        gridctl.try_lock().close()

    def test_a_dry_run_needs_another_root(self):
        """Half of the work would be done on the real system."""
        done = subprocess.run([sys.executable, "-I", str(self.tree / "vm/cybertron-update"), "recover"], capture_output=True,
                              text=True, timeout=60, env={"PATH": os.environ["PATH"], "DRY_RUN": "1"})
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("needs CYBERTRON_UPDATE_ROOT", done.stderr)

    def test_stopping_the_unit_counts_as_a_failure(self):
        """Otherwise systemd would not start the recovery unit."""
        module = load_updater(self.root)
        previous = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)

        def stopped(updater):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
        with mock.patch.object(module.Updater, "upgrade", stopped), self.assertRaises(SystemExit) as caught:
            module.main(["upgrade"])
        self.assertEqual(caught.exception.code, 1)


class ProcessTests(FolderCase):
    """The real Machine, as far as it works without root and systemd."""

    def setUp(self):
        super().setUp()
        self.module = load_updater(self.root)
        self.machine = self.module.Machine()
        self.lines = []
        self.beats = 0

    def beat(self):
        self.beats += 1

    def stream(self, script, seconds=30.0):
        return self.machine.stream(["/bin/bash", "-c", script], seconds, self.lines.append, self.beat)

    def test_commands(self):
        with mock.patch.object(self.module, "DRY", False):
            self.assertEqual(self.machine.run(["/bin/sh", "-c", "echo out; echo problem >&2; exit 3"]), (3, "out\nproblem\n"))
            self.assertEqual(self.machine.run(["/nowhere/command"])[0], 127)
            self.assertEqual(self.machine.run(["/bin/sleep", "20"], 0.2)[0], 124)
            self.assertEqual(self.machine.must(["/bin/echo", "fine"]), "fine\n")
            with self.assertRaisesRegex(self.module.Stop, "^There was an unexpected error on the grid machine.$") as caught:
                self.machine.must(["/bin/sh", "-c", "echo really; exit 1"])
            self.assertRegex(caught.exception.detail, r"/bin/sh -c .* failed \(exit 1\): really")
        self.assertEqual(self.machine.run(["/bin/sh", "-c", "exit 3"]), (0, ""))        # not in a test

    def test_the_state_of_a_unit(self):
        output = "MainPID=12\nActiveState=active\nInvocationID=ab=c\n"
        with mock.patch.object(self.machine, "run", return_value=(0, output)):
            self.assertEqual(self.machine.unit("x"), {"MainPID": "12", "ActiveState": "active", "InvocationID": "ab=c"})
        with mock.patch.object(self.machine, "run", return_value=(127, "systemctl is missing")):
            self.assertEqual(self.machine.unit("x"), {})

    def test_answers(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/api/auth" else 404)
                self.end_headers()

            def log_message(self, *given):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            port = server.server_address[1]
            self.assertEqual(self.machine.answer("127.0.0.1", port), 200)
            server.shutdown()
        self.assertIsNone(self.machine.answer("127.0.0.1", port))

    def test_answers_of_something_else_on_the_port(self):
        """A program can take it while the server is down. It must not keep the updater waiting, or look like the server."""
        self.machine.ANSWER_LIMIT = 0.6
        requests = []

        def serve(listener, parts):
            with listener, listener.accept()[0] as connection:
                requests.append(connection.recv(4096))
                with contextlib.suppress(OSError):
                    for part in parts:
                        connection.sendall(part)
                        time.sleep(0.2)

        for parts, expected in (([b"H"] * 50, None), ([b""] * 50, None), ([b"x" * 1000] * 50, None), ([], None), ([b"HTTP/1.1 OK\r\n"], None),
                                ([b"HTTP/1.1 100 Continue\r\n\r\n"] * 50, 100), ([b"HTTP/1.1 4", b"03 Forbidden\r\n"], 403)):
            with self.subTest(parts[:2]):
                listener = socket.create_server(("127.0.0.1", 0))
                thread = threading.Thread(target=serve, args=(listener, parts), daemon=True)
                port, started = listener.getsockname()[1], time.monotonic()
                thread.start()
                self.assertEqual(self.machine.answer("127.0.0.1", port), expected)
                self.assertLess(time.monotonic() - started, 3)
                self.assertEqual(requests[-1].split(b"\r\n")[:2], [b"GET /api/auth HTTP/1.1", b"Host: 127.0.0.1:%d" % port])

    def test_who_runs_provision_by_hand(self):
        """Every account can have a process of root with that name: sudo, while it asks for a password."""
        self.machine.PROC = self.root / "proc"
        put(self.root / "proc/self", "no number")
        for number, (words, program, expected) in enumerate((
                (["bash", "/opt/cybertron/vm/provision.sh", "--auth", "none"], "/usr/bin/bash", True),
                (["/bin/bash", "-e", "vm/provision.sh"], "/usr/bin/bash", True), (["./provision.sh"], "/usr/bin/bash (deleted)", True),
                (["sudo", "provision.sh"], "/usr/bin/sudo", False), (["su", "provision.sh"], "/usr/bin/su", False),
                (["bash", "other.sh", "--log", "provision.sh"], "/usr/bin/bash", False), ([], "/usr/bin/bash", False))):
            with self.subTest(words):
                shutil.rmtree(self.root / "proc/7", True)
                put(self.root / "proc/7/cmdline", "".join(word + "\0" for word in words))
                link(self.root / "proc/7/exe", program)
                self.assertIs(self.machine.manual_run(), expected)
        put(self.root / "proc/7/cmdline", "bash\0provision.sh\0")
        self.assertTrue(self.machine.manual_run())
        put(self.root / "proc/7/cmdline", "bash\0provision.sh\0" + "x" * 1000000)
        self.assertTrue(self.machine.manual_run())
        # A program can have thousands of processes with a long command line each. Nobody reads them.
        opened, original = [], open
        with mock.patch("builtins.open", lambda path, *given, **options: (opened.append(str(path)), original(path, *given, **options))[1]):
            with mock.patch.object(self.module, "ROOT_UID", os.getuid() + 1):
                self.assertFalse(self.machine.manual_run())
            link(self.root / "proc/7/exe", "/usr/bin/python3")
            self.assertFalse(self.machine.manual_run())
        self.assertEqual(opened, [])

    def test_output(self):
        self.assertEqual(self.stream("echo one; echo two >&2; printf three; exit 4"), 4)
        self.assertEqual(self.lines, ["one", "two", "three"])
        self.assertGreater(self.beats, 0)
        self.assertEqual(self.stream('echo "$CYBERTRON_UPDATE_RUN $(id -u)"; read x || echo no input'), 0)
        self.assertEqual(self.lines[3:], ["1 %d" % os.getuid(), "no input"])

    def test_output_without_an_end_of_line(self):
        self.assertEqual(self.stream("head -c 300000 /dev/zero | tr '\\0' x; printf '\\377\\n'"), 0)
        self.assertEqual(sum(map(len, self.lines)), 300001)
        self.assertLess(max(map(len, self.lines)), 200000)

    def test_something_that_goes_on_in_the_background(self):
        """It keeps the output open. The script has ended all the same."""
        started = time.monotonic()
        self.assertEqual(self.stream("sleep 30 & echo $!; echo end"), 0)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.lines[1], "end")
        os.kill(int(self.lines[0]), signal.SIGKILL)

    def test_the_time_limit(self):
        """Everything that was started goes too, also when it does not listen."""
        self.machine.PATIENCE = 0.3
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.stream("trap '' TERM; (trap '' TERM; echo $BASHPID $$ >&2; while :; do sleep 0.1; done) & echo $!; "
                        "while :; do sleep 0.1; done", 1)
        self.assertLess(time.monotonic() - started, 10)
        child = int(next(line for line in self.lines if line.isdigit()))
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("the child is still running")

    def test_a_crash_while_it_runs(self):
        def line(text):
            raise Crash
        self.machine.PATIENCE = 0.3
        with self.assertRaises(Crash):
            self.machine.stream(["/bin/bash", "-c", "echo x; sleep 30"], 30, line, self.beat)

    def helper(self, script, *, limit=1000, seconds=20.0, source=None):
        put(self.root / "cybertron-update", "import sys, time\n" + script)
        received = bytearray()
        with mock.patch.object(self.module, "HERE", self.root):
            self.machine.helper("nobody", "nogroup", ["x"], sink=received.extend, limit=limit, seconds=seconds, beat=self.beat,
                                source=source)
        return bytes(received)

    def test_helpers(self):
        source = put(self.root / "source", "given")
        self.assertEqual(self.helper("print(sys.stdin.read(), sys.argv[1:])", source=source), b"given ['x']\n")
        for script, options, expected, detail in (
                ("sys.stdout.write('x' * 1001)", {}, "More data arrived than is allowed", "^$"),
                ("print('what it says', file=sys.stderr); print('the reason', file=sys.stderr); sys.exit(1)", {}, "^the reason$",
                 "^what it says$"),
                ("print('the reason', file=sys.stderr); sys.exit(1)", {}, "^the reason$", "^$"),
                ("sys.exit(3)", {}, "^There was an unexpected error on the grid machine.$", "exit code 3\\.$"),
                ("print(\"can't open file '/x'\", file=sys.stderr); sys.exit(2)", {},      # Python itself
                 "^There was an unexpected error on the grid machine.$", "exit code 2\\. can't open file '/x'$"),
                ("sys.stderr.write(chr(0)); sys.exit(4)", {}, "^There was an unexpected error on the grid machine.$", "exit code 4"),
                ("time.sleep(30)", {"seconds": 0.5}, "took too long", "^$"),
                ("import os; os.close(1); os.close(2); time.sleep(30)", {}, "did not end and was stopped", "^$")):
            self.machine.PATIENCE = 0.5 if "close" in script else 10
            with self.subTest(script):
                with self.assertRaisesRegex(self.module.Stop, expected) as caught:
                    self.helper(script, **options)
                self.assertRegex(caught.exception.detail, detail)

    def test_errors_from_a_process_to_the_page(self):
        """What main() writes is what helper() reads: the last line for the user, the one before it for the log."""
        self.addCleanup(os.umask, os.umask(0o022))      # main() sets another one
        for error, expected, detail in (
                (self.module.release.ReleaseError("network", "It could not be reached.", "gaierror: [Errno -3] no name"),
                 "It could not be reached.", "gaierror: [Errno -3] no name"),
                (self.module.Stop("A sentence."), "A sentence.", ""),
                (OSError(28, "No space left on device"), "The disk of the grid machine is full.", "OSError: [Errno 28] No space left on device"),
                (sqlite3.OperationalError("disk I/O error"), "The database could not be read or written.", "OperationalError: disk I/O error"),
                (MemoryError(), "There was an unexpected error on the grid machine.", "MemoryError")):
            with self.subTest(expected):
                problems = io.StringIO()
                with mock.patch.object(self.module, "helper_manifest", side_effect=error), contextlib.redirect_stderr(problems):
                    self.assertEqual(self.module.main(["helper-manifest", "a/b", "mac"]), 1)
                with self.assertRaises(self.module.Stop) as caught:
                    self.helper("sys.stderr.write(%r); sys.exit(1)" % problems.getvalue())
                self.assertEqual((str(caught.exception), caught.exception.detail), (expected, detail))

    def test_a_helper_that_talks_without_end_about_its_problem(self):
        with self.assertRaises(self.module.Stop) as caught:
            self.helper("sys.stderr.write('\\x1b[31m' + 'y' * 100000); sys.exit(1)")
        self.assertLessEqual(len(str(caught.exception)), 500)
        self.assertNotIn("\x1b", str(caught.exception))

    def test_answers_of_helpers(self):
        for output in (b"", b"[]", b"1", b"{", b"[" * 100000, b'{"a": 1} x'):
            with mock.patch.object(self.machine, "helper", lambda *given, sink, **options: sink(output)):
                with self.assertRaisesRegex(self.module.Stop, "gave no"):
                    self.machine.database(["size"], self.beat)
                with self.assertRaisesRegex(self.module.Stop, "no usable answer"):
                    self.machine.fetch_manifest(release.Identity("a/b", "mac"), self.beat)
        answer = json.dumps(["YQ==", "Yg==", "Yw==", "ZA=="]).encode()
        with mock.patch.object(self.machine, "helper", lambda *given, sink, **options: sink(answer)):
            self.assertEqual(self.machine.fetch_manifest(release.Identity("a/b", "mac"), self.beat), (b"a", [b"b", b"c"]))

    @needs_ssh_keygen
    def test_the_work_on_the_database_in_its_own_process(self):
        build_grid(self.root, Key(self.root))
        data = self.root / "var/lib/cybertron"
        size = self.machine.database(["size"], self.beat)
        self.assertEqual(size["device"], os.stat(data).st_dev)
        self.assertGreater(size["bytes"], 10000)
        number = self.machine.database(["snapshot"], self.beat)["inode"]
        self.assertEqual(os.stat(data / "update/snapshot.db").st_ino, number)
        self.assertEqual(os.stat(data / "update/snapshot.db").st_mode & 0o777, 0o600)
        self.assertEqual(self.machine.database(["check", str(number)], self.beat), {"state": "ready"})
        self.assertEqual(self.machine.database(["check", str(number + 1)], self.beat)["state"], "unusable")
        self.assertEqual(self.machine.database(["restore", str(number)], self.beat), {"kill": False, "sessions_ended": 0, "unreadable": ""})
        self.assertEqual(self.machine.database(["check", str(number)], self.beat), {"state": "complete"})
        os.unlink(data / "grid.db")
        with self.assertRaisesRegex(self.module.Stop, "^There is no database.$"):
            self.machine.database(["snapshot"], self.beat)

    def test_which_users(self):
        """The downloads run as nobody, the work on the database as the user of the server."""
        with mock.patch.object(self.machine, "helper", side_effect=self.module.Stop("x")) as helper:
            for call in (lambda: self.machine.fetch_manifest(release.Identity("a/b", "mac"), self.beat),
                         lambda: self.machine.fetch_tarball(self.root, 10, self.root / "x", self.beat),
                         lambda: self.machine.database(["size"], self.beat)):
                with self.assertRaises(self.module.Stop):
                    call()
        self.assertEqual([call.args[:2] for call in helper.call_args_list],
                         [("nobody", "nogroup"), ("nobody", "nogroup"), ("cybertron", "cybertron")])
        with mock.patch.object(self.module, "DRY", False), \
                mock.patch.object(self.module.subprocess, "Popen", side_effect=OSError("stop here")) as start:
            with self.assertRaises(OSError):
                self.machine.helper("nobody", "nogroup", ["x"], sink=print, limit=1, seconds=1, beat=self.beat)
        options = start.call_args.kwargs
        self.assertEqual((options["user"], options["group"], options["extra_groups"], options["umask"]), ("nobody", "nogroup", [], 0o077))


class ServerTests(FolderCase):
    """The server never opens a database that is being put back (server/cybertron/app.py)."""

    def create(self, text):
        status = self.root / "status.json"
        if text is not None:
            put(status, text)
        with mock.patch.object(server_app, "_UPDATE_STATUS_FILE", status):
            app = server_app.create_app(data_dir=self.root / "data", web_dir=self.root, novnc_dir=self.root, fake=True,
                                        auth_mode="none", bind="127.0.0.1", runtime_factory=lambda ctx: None)
        app["ctx"].db.close()

    def test_it_refuses_to_start(self):
        with self.assertRaisesRegex(RuntimeError, "being put back after a failed upgrade"):
            self.create('{"state": "rolling_back", "database": "restoring"}')
        self.assertEqual(os.listdir(self.root / "data"), [])

    def test_it_starts(self):
        for text in (None, "", "{", "[]", '"restoring"', '{"state": "rolling_back"}', '{"state": "rolled_back", "database": null}'):
            with self.subTest(text):
                self.create(text)
                self.assertTrue((self.root / "data/grid.db").exists())

    def test_it_looks_at_the_file_of_the_updater(self):
        updater = load_updater(self.root)
        with mock.patch.dict(os.environ):
            os.environ.pop("CYBERTRON_UPDATE", None)
            fresh = load_script(REPO / "common/cybertron_common/paths.py", "fresh_paths")
        self.assertEqual(str(fresh.UPDATE_STATUS_FILE), updater.STATE + "/status.json")
        self.assertEqual(str(fresh.RELEASE_SIGNERS_FILE), updater.TRUST + "/current/release-signers")
        self.assertEqual(server_app._UPDATE_STATUS_FILE, paths.UPDATE_STATUS_FILE)


if __name__ == "__main__":
    unittest.main()
