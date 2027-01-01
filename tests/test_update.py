"""The updater, vm/cybertron-update (SPEC section 12): upgrades that succeed, are refused, or fail and go back.

It runs here on real files, databases and signatures in a temporary folder; update_support.py plays systemd,
provision.sh, GitHub and the clock. Interruptions have a file of their own, test_update_recovery.py.
"""
from __future__ import annotations

import contextlib
import errno
import http.server
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from release_support import Key, needs_ssh_keygen
from update_support import (NEW, OLD, POLICIES, REPO, REWRITTEN, SSH_RULE, TAG, TOKEN, Crash, Grid, Release, code_tree, picture, put,
                            rows)

GRID: Grid | None = None
FOLDER = None


def setUpModule():
    global GRID, FOLDER
    if os.access("/usr/bin/ssh-keygen", os.X_OK):
        FOLDER = tempfile.TemporaryDirectory(prefix="ct-update-")
        GRID = Grid(Path(FOLDER.name))


def tearDownModule():
    if FOLDER:
        FOLDER.cleanup()


SYSTEM = ("opt", "etc", "usr")          # everything but the data, which is compared by content
DATA = "var/lib/cybertron/"
STATE = "var/lib/cybertron-update/"


@needs_ssh_keygen
class UpdateCase(unittest.TestCase):
    def machine(self, **attributes):
        machine = GRID.machine(**attributes)
        self.addCleanup(shutil.rmtree, machine.root, True)
        return machine

    def offer(self, machine, version=NEW, signer=None, tree=None, **changes):
        """Another release than the good one."""
        machine.release = Release(signer or GRID.key, tree or GRID.tree, version, **changes)

    def messages(self, machine):
        return [row[0] for row in rows(machine.root / DATA / "grid.db", "SELECT content FROM messages ORDER BY id")]

    def sessions(self, machine):
        return {row[0] for row in rows(machine.root / DATA / "grid.db", "SELECT token_hash FROM sessions")}

    def setting(self, machine, key):
        found = rows(machine.root / DATA / "grid.db", "SELECT value FROM settings WHERE key='%s'" % key)
        return found[0][0] if found else None

    def assert_plain(self, status):
        """The page shows this to everybody: no exception, and no folder of the data. Only a refusal can name one,
        for whoever has to free some space there, for example."""
        path = "" if status["message"].endswith("Nothing was changed.") else "|/var/lib"
        for text in [status["message"], *status["warnings"]]:
            self.assertNotRegex(text, r"\w(Error|Exception)\b|Errno|Traceback|exit code" + path)

    def assert_detail(self, machine, expected):
        """What was left out of the message is in the folded part of the page, and in the log."""
        self.assertRegex("\n".join(machine.status()["details"]), expected)
        self.assertRegex((machine.root / STATE / "update.log").read_text(), expected)

    def assert_clean(self, machine):
        """Nothing is left of an upgrade that is over."""
        self.assertIsNone(machine.marker())
        self.assertEqual({name for name in os.listdir(machine.root / STATE)} - {"status.json", "seen.json", "update.log", ".lock"}, set())
        self.assertEqual({name for name in os.listdir(machine.root / "opt")} - {"cybertron", "cybertron.prev"}, set())
        self.assertFalse((machine.root / "etc/cybertron/.update-reserve").exists())
        self.assertNotIn("database", machine.status())
        work = machine.root / DATA / "update"
        if work.exists():
            self.assertEqual(set(os.listdir(work)) - {"previous.db", "replaced"}, set())

    def rolled_back(self, machine, expected=".", state="rolled_back"):
        """Every file is as it was, except the ones a rollback leaves alone on purpose."""
        before = picture(machine.root, *SYSTEM)
        status = machine.upgrade()
        self.assertEqual(status["state"], state, status)
        self.assertRegex(status["message"], expected)
        self.assert_plain(status)
        self.assert_restored(machine, before)
        self.assert_clean(machine)
        return status

    def assert_restored(self, machine, before):
        """Folders that the new version made for its files may stay, empty."""
        after = picture(machine.root, *SYSTEM)
        new = {name for name in after if name not in before and after[name][1] is None}
        self.assertEqual({name: value for name, value in after.items() if name not in new}, before)


class SuccessTests(UpdateCase):
    def test_an_upgrade(self):
        machine = self.machine()
        before = picture(machine.root, "opt/cybertron")
        program = picture(machine.root, "etc/cybertron/programs", "etc/sudoers.d/cybertron-program-scout")
        status = machine.upgrade()
        self.assertEqual((status["state"], status["tag"], status["from_version"]), ("done", TAG, OLD), status)
        self.assertEqual(machine.version(), NEW)
        self.assert_clean(machine)
        # the version before is kept, and so is its database
        kept = {"opt/cybertron" + name[len("opt/cybertron.prev"):]: value
                for name, value in picture(machine.root, "opt/cybertron.prev").items()}
        self.assertEqual(kept, before)
        self.assertEqual(rows(machine.root / DATA / "update/previous.db", "SELECT content FROM messages"),
                         [("from before the upgrade",)])
        self.assertEqual(self.messages(machine), ["from before the upgrade", "written by the new version"])
        self.assertEqual(picture(machine.root, "etc/cybertron/programs", "etc/sudoers.d/cybertron-program-scout"), program)
        self.assertEqual(json.loads((machine.root / STATE / "seen.json").read_text())["version"], NEW)
        self.assertEqual(machine.server_starts, [(NEW, False, False)])

    def test_options_of_the_installation(self):
        machine = self.machine()
        machine.upgrade()
        (script, options), = machine.provision_runs
        self.assertEqual(script, "/" + STATE + "staging/tree/cybertron-mac-%s/vm/provision.sh" % TAG)
        self.assertEqual(options, ["--browser", "chromium", "--source-commit", machine.release.manifest["commit"],
                                   "--release-date", "2027-01-20T00:00:00Z"])

    def test_the_trust_root_is_replaced_after_the_health_check(self):
        machine = self.machine()
        trust = machine.root / "usr/local/lib/cybertron-update"
        seen = []
        answer = machine.answer
        machine.answer = lambda *where: (seen.append(os.readlink(trust / "current")), answer(*where))[1]
        status = machine.upgrade()
        self.assertEqual(status["warnings"], ["a warning of 0.3.0"])
        self.assertEqual(set(seen), {OLD})
        self.assertEqual((os.readlink(trust / "current"), os.readlink(trust / "previous")), (NEW, OLD))
        self.assertEqual(sorted(os.listdir(trust)), [OLD, NEW, "current", "previous"])
        self.assertIn("systemctl enable cybertron-update-boot.service cybertron-update-recover.service", machine.log)

    def test_what_was_installed_is_on_the_disk_before_the_upgrade_counts_as_good(self):
        """After a power loss in ``committing`` nobody looks any more whether the new files are whole."""
        machine = self.machine()
        synced = []
        machine.sync = lambda: synced.append((machine.marker()["state"], machine.version()))
        self.assertEqual(machine.upgrade()["state"], "done")
        self.assertEqual(synced, [("backing_up", OLD), ("checking", NEW), ("committing", NEW)])

    def test_units_of_the_updater_that_cannot_be_renewed(self):
        machine = self.machine(failing={"systemctl enable": 1})
        status = machine.upgrade()
        self.assertEqual(status["state"], "done")
        self.assertTrue([text for text in status["warnings"] if text.startswith("The units of the updater could not be renewed")])
        self.assertIn("The units of the updater could not be renewed. The system did not accept the new ones.", status["warnings"])
        self.assert_detail(machine, r"systemctl enable cybertron-update-boot\.service failed \(exit 1\)")
        self.assertFalse([text for text in status["warnings"] if "old one stays" in text])
        self.assertEqual(os.readlink(machine.root / "usr/local/lib/cybertron-update/current"), NEW)

    def test_space_is_set_aside_on_every_disk(self):
        files = {"/var/lib/cybertron-update": STATE + "reserve", "/opt": "opt/cybertron.reserve",
                 "/etc": "etc/cybertron/.update-reserve", "/usr": "usr/local/lib/cybertron-update/.reserve"}
        for disks, expected in (({}, {STATE + "reserve"}), ({"/opt": 2}, {STATE + "reserve", "opt/cybertron.reserve"}),
                                ({path: number for number, path in enumerate(files)}, set(files.values()))):
            with self.subTest(disks):
                machine = self.machine(devices=disks)
                machine.module.RESERVE = machine.module.MIB
                found = set()
                machine.during_provision = lambda: found.update(
                    name for name in files.values() if (machine.root / name).exists()
                    and (machine.root / name).stat().st_size == machine.module.MIB)
                self.assertEqual(machine.upgrade()["state"], "done")
                self.assertEqual(found, expected)
                self.assert_clean(machine)
                self.assertFalse((machine.root / files["/usr"]).exists())

    def test_a_new_list_of_keys_is_taken_over(self):
        machine = self.machine()
        other = Key(machine.root, "other")
        tree = code_tree(machine.root / "tree", NEW, GRID.key.line + other.line)
        self.offer(machine, tree=tree)
        self.assertEqual(machine.upgrade()["state"], "done")
        signers = machine.root / "usr/local/lib/cybertron-update/current/release-signers"
        self.assertEqual(signers.read_text(), GRID.key.line + other.line)

    def not_renewed(self, machine, reason):
        """The upgrade succeeds, the old updater stays, and the one sentence about it has the reason."""
        trust = picture(machine.root, "usr/local/lib/cybertron-update")
        status = machine.upgrade()
        self.assertEqual((status["state"], machine.version()), ("done", NEW))
        told, = [text for text in status["warnings"] if "updater" in text]
        self.assertEqual(told, "The updater itself could not be renewed, so the old one stays. " + reason)
        self.assertNotIn("unexpected", told)
        self.assertNotRegex(told, r"SHA256|/usr/|/var/|--self-check")
        self.assert_plain(status)
        after = picture(machine.root, "usr/local/lib/cybertron-update")
        self.assertEqual({name: value for name, value in after.items() if "/.new" not in name}, trust)
        return status

    def test_a_list_of_keys_that_would_lock_the_grid_out_is_not_taken_over(self):
        """The release installed just now must verify with the new list."""
        for name, line, reason in (
                ("empty", "", "The new version has no release key, so its updater could not check any release."),
                ("other", None, "The new version does not know the key that this release is signed with, so its updater could "
                                "not check the next one.")):
            with self.subTest(name):
                machine = self.machine()
                other = Key(machine.root, "other")
                self.offer(machine, tree=code_tree(machine.root / "tree", NEW, other.line if line is None else line))
                status = self.not_renewed(machine, reason)
                if name == "other":         # which keys, for whoever makes the releases
                    self.assertEqual(status["details"], ["This release is signed with %s. The new version knows only %s."
                                                         % (GRID.key.fingerprint, other.fingerprint)])
                    self.assert_detail(machine, re.escape(GRID.key.fingerprint))
                else:
                    self.assertEqual(status["details"], [])

    def test_a_new_updater_that_does_not_work(self):
        """What Python says about it is a detail."""
        for name, text, reason, detail in (
                ("vm/cybertron-update", "x = (\n", "The new updater does not work on this machine.",
                 r"self-check ended with exit code 1: .*SyntaxError"),
                ("common/cybertron_common/release.py", "raise SystemExit(7)\n", "The new updater does not work on this machine.",
                 r"self-check ended with exit code 7"),
                ("vm/systemd/cybertron-update.service", "[Service]\n", "A part of the new updater is damaged.",
                 r"The unit cybertron-update\.service is damaged\.")):
            with self.subTest(name):
                machine = self.machine()
                tree = code_tree(machine.root / "tree", NEW, GRID.key.line)
                put(tree / name, text)
                self.offer(machine, tree=tree)
                self.not_renewed(machine, reason)
                self.assert_detail(machine, detail)

    def test_files_of_the_new_updater_that_cannot_be_written(self):
        for error, reason, detail in (
                (PermissionError(errno.EPERM, "Operation not permitted"), "The files of the new one could not be put in place.",
                 "PermissionError: .*not permitted"),
                (OSError(errno.ENOSPC, "No space left on device"), "The disk of the grid machine is full.", "No space left")):
            with self.subTest(reason):
                machine = self.machine()
                with mock.patch.object(machine.module, "replace_trust", side_effect=error):
                    self.not_renewed(machine, reason)
                self.assert_detail(machine, detail)

    def test_the_next_upgrade_deletes_what_the_one_before_kept(self):
        machine = self.machine()
        machine.upgrade()
        newer = "0.4.0"
        tree = code_tree(machine.root / "tree", newer, GRID.key.line)
        self.offer(machine, newer, tree=tree, released_at="2027-01-25T00:00:00Z")
        status = machine.upgrade("v" + newer)
        self.assertEqual((status["state"], machine.version()), ("done", newer), status)
        kept = json.loads((machine.root / "opt/cybertron.prev/VERSION.json").read_text())
        self.assertEqual(kept["version"], NEW)
        trust = machine.root / "usr/local/lib/cybertron-update"
        self.assertEqual(sorted(os.listdir(trust)), [NEW, newer, "current", "previous"])

    def test_what_everybody_may_read_has_no_secret(self):
        machine = self.machine()
        machine.provision_output = {NEW: ["Setup token: abcdefgh12345678", "[cybertron] Setup token:  abcdefgh12345678",
                                          "\x1b[1;36m[cybertron]\x1b[0m the token is %s, really" % TOKEN]}
        machine.upgrade()
        path = machine.root / STATE / "status.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        for text in (path.read_text(), (machine.root / STATE / "update.log").read_text()):
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("abcdefgh12345678", text)
        lines = machine.status()["lines"]
        self.assertIn("[cybertron] installing 0.3.0", lines)
        self.assertIn("[cybertron] the token is (hidden), really", lines)
        self.assertEqual([line for line in lines if not line.startswith("[cybertron]") or "\x1b" in line], [])
        self.assertIn("some output of apt", (machine.root / STATE / "update.log").read_text())
        self.assertEqual((machine.root / STATE / "update.log").stat().st_mode & 0o777, 0o600)
        self.assertEqual((machine.root / STATE / "seen.json").stat().st_mode & 0o777, 0o600)

    def test_a_tool_daemon_that_stays_off_is_only_a_warning(self):
        machine = self.machine()
        machine.during_provision = lambda: machine.units.update({"cybertron-programd@scout.service": "failed"})
        status = machine.upgrade()
        self.assertEqual(status["state"], "done")
        self.assertIn("These tool daemons are not running any more: cybertron-programd@scout.service", status["warnings"])

    def test_a_server_that_refuses_this_machine_has_answered(self):
        machine = self.machine()
        env = machine.root / "etc/cybertron/cybertron.env"
        env.write_text(env.read_text().replace("127.0.0.1", "192.168.1.5") + "CYBERTRON_ALLOW_FROM=192.168.1.9\n")
        checked = mock.Mock(return_value=403)
        machine.answer = checked
        machine.during_provision = lambda: env.write_text(env.read_text().replace("127.0.0.1", "192.168.1.5"))
        self.assertEqual(machine.upgrade()["state"], "done")
        checked.assert_called_with("192.168.1.5", 7717)
        machine = self.machine(answer=mock.Mock(return_value=403))
        self.assertNotEqual(machine.upgrade()["state"], "done")     # bound to this machine: 403 is no answer


class RefusedTests(UpdateCase):
    """Nothing but the status and the log may change."""

    def refused(self, machine, expected, tag=TAG, downloaded=False):
        before = picture(machine.root, *SYSTEM)
        messages = self.messages(machine)
        status = machine.upgrade(tag)
        self.assertEqual(status["state"], "failed", status)
        self.assertRegex(status["message"], expected)
        self.assertRegex(status["message"], r"[.!?] Nothing was changed\.\Z")
        self.assert_plain(status)
        self.assertEqual(picture(machine.root, *SYSTEM), before)
        self.assertEqual(self.messages(machine), messages)
        self.assertEqual(machine.server_starts, [])
        self.assertEqual(machine.provision_runs, [])
        self.assertEqual("fetch tarball" in machine.log, downloaded)
        self.assert_clean(machine)
        return status

    def settings(self, machine, old, new):
        path = machine.root / "etc/cybertron/cybertron.env"
        self.assertIn(old, path.read_text())
        path.write_text(path.read_text().replace(old, new))

    # --- policy and setup ---

    def test_web_upgrades_are_off_unless_root_switched_them_on(self):
        for line in ("", "CYBERTRON_WEB_UPDATES=off\n", "CYBERTRON_WEB_UPDATES=yes\n"):
            with self.subTest(line):
                machine = self.machine()
                self.settings(machine, "CYBERTRON_WEB_UPDATES=on\n", line)
                self.refused(machine, "switched o")
                self.assertEqual([text for text in machine.log if "fetch" in text], [])

    def test_other_systems(self):
        machine = self.machine()
        put(machine.root / "etc/os-release", 'ID=ubuntu\nVERSION_ID="26.04"\n')
        self.refused(machine, "only upgraded from the web on Ubuntu 24.04")

    def test_provision_running_by_hand(self):
        self.refused(self.machine(by_hand=True), "by hand right now")

    def test_a_refusal_leaves_the_folders_of_a_running_installation_alone(self):
        """For a moment the only copy of the code is in them."""
        for line, reason in (("on", "by hand right now"), ("off", "switched off")):
            with self.subTest(reason):
                machine = self.machine(by_hand=True)
                self.settings(machine, "CYBERTRON_WEB_UPDATES=on", "CYBERTRON_WEB_UPDATES=" + line)
                for name in ("cybertron.new.123", "cybertron.old.123"):
                    put(machine.root / "opt" / name / "file", "x")
                before = picture(machine.root, *SYSTEM)
                self.assertRegex(machine.upgrade()["message"], reason)
                self.assertEqual(picture(machine.root, *SYSTEM), before)

    def test_an_older_copy_of_the_code(self):
        """Kept since the last upgrade. It stays until the copy of this one is complete."""
        machine = self.machine()
        put(machine.root / "opt/cybertron.prev/VERSION.json", '{"version": "0.1.0"}')
        self.settings(machine, "CYBERTRON_WEB_UPDATES=on", "CYBERTRON_WEB_UPDATES=off")
        self.refused(machine, "switched off")
        self.settings(machine, "CYBERTRON_WEB_UPDATES=off", "CYBERTRON_WEB_UPDATES=on")
        with mock.patch.object(machine.module.shutil, "copytree", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.refused(machine, "The disk of the grid machine is full", downloaded=True)
        installed = picture(machine.root, "opt/cybertron")
        machine.helper_errors = {"snapshot": "no"}
        self.assertEqual(machine.upgrade()["state"], "failed")
        self.assertEqual(picture(machine.root, "opt/cybertron"), installed)
        self.assert_clean(machine)

    def test_settings_that_the_installation_would_fill_in(self):
        for name in ("CYBERTRON_PORT", "CYBERTRON_BIND", "CYBERTRON_AUTH"):
            with self.subTest(name):
                machine = self.machine()
                path = machine.root / "etc/cybertron/cybertron.env"
                path.write_text(re.sub(r"(?m)^%s=.*\n" % name, "", path.read_text()))
                self.refused(machine, "no line %s=" % name)
        machine = self.machine()
        self.settings(machine, "CYBERTRON_BIND=127.0.0.1", "CYBERTRON_BIND=0.0.0.0")
        self.refused(machine, "no line CYBERTRON_ALLOW_FROM=")
        machine = self.machine()
        self.settings(machine, "CYBERTRON_DATA=/var/lib/cybertron", "CYBERTRON_DATA=/srv/data")
        self.refused(machine, "data of this grid is not in")

    def test_a_trust_root_that_others_can_change(self):
        for name in ("usr/local/lib", "usr/local/lib/cybertron-update/0.2.0/release-signers"):
            with self.subTest(name):
                machine = self.machine()
                os.chmod(machine.root / name, 0o777)
                self.refused(machine, "can be changed by others than root")

    def test_no_key(self):
        machine = self.machine()
        put(machine.root / "usr/local/lib/cybertron-update/0.2.0/release-signers", "# none\n")
        self.refused(machine, "No release key is installed")
        self.assertEqual([text for text in machine.log if "fetch" in text], [])

    # --- the release ---

    def test_downgrades(self):
        """The same answer whether or not this grid has already seen a newer release."""
        for version in ("0.1.9", "0.0.1"):
            machine = self.machine()
            self.offer(machine, version, tree=code_tree(machine.root / "tree", version, GRID.key.line), min_from="0.0.1",
                       min_updater="0.0.1", launcher_min={"mac": "0.0.1", "windows": "0.0.1"})
            self.refused(machine, "The installed version 0.2.0 is newer than the newest release", "v" + version)

    def test_the_same_version(self):
        machine = self.machine()
        self.offer(machine, OLD, tree=code_tree(machine.root / "tree", OLD, GRID.key.line))
        self.refused(machine, "Version 0.2.0 is already installed", "v" + OLD)

    def test_a_release_older_than_one_already_seen(self):
        machine = self.machine()
        put(machine.root / STATE / "seen.json", json.dumps({"version": "0.4.0", "released_at": "2027-01-21T00:00:00Z"}), 0o600)
        self.refused(machine, "already seen v0.4.0")
        self.assertEqual(json.loads((machine.root / STATE / "seen.json").read_text())["version"], "0.4.0")

    def test_releases_that_are_not_accepted(self):
        for changes, expected in (
                ({"expires_at": "2027-01-31T00:00:00Z"}, "expired on 2027-01-31"),
                ({"released_at": "2027-02-04T00:00:00Z"}, "in the future"),
                ({"manual": True, "manual_reason": "new layout"}, "by hand: new layout"),
                ({"layout": 3}, "another layout"),
                ({"min_from": "0.2.1"}, "can be installed from version 0.2.1 on"),
                ({"min_updater": "0.2.1"}, "needs updater 0.2.1"),
                ({"repo": "MrLazerus/Cybertron"}, "only updated from MrLazerus/Cybertron-Mac"),
                ({"edition": "windows", "tarball": None}, "windows|manifest|tarball")):
            with self.subTest(changes):
                machine = self.machine()
                if "tarball" in changes:
                    changes["tarball"] = {**machine.release.manifest["tarball"], "name": "cybertron-windows-v0.3.0.tar.gz"}
                self.offer(machine, **changes)
                self.refused(machine, expected)

    def test_an_updater_that_is_too_old_says_how_to_renew_it(self):
        """Upgrading by hand alone would not help: that leaves the updater as it is."""
        machine = self.machine()
        self.offer(machine, min_updater="0.2.1")
        message = self.refused(machine, "provision.sh --replace-release-key")["message"]
        self.assertIn("The keys installed here: %s." % GRID.key.fingerprint, message)

    def test_another_tag_than_the_newest(self):
        self.refused(self.machine(), "The newest release is v0.3.0, not v0.2.5", "v0.2.5")

    def test_signatures(self):
        machine = self.machine()
        self.offer(machine, signer=Key(machine.root, "other"))
        self.refused(machine, "key that is not installed here")
        machine = self.machine()
        self.offer(machine)
        machine.release.raw = machine.release.raw.replace(b"0.3.0", b"0.3.1")
        self.refused(machine, "signature of this release is not valid")

    def test_another_tarball(self):
        machine = self.machine()
        self.offer(machine)
        machine.release.tarball = machine.release.tarball[:-1] + b"x"
        self.refused(machine, "not the one that was signed", downloaded=True)

    def test_layouts_that_do_not_match(self):
        machine = self.machine()
        put(machine.root / "etc/cybertron/layout", "3\n")
        self.refused(machine, "another layout")
        machine = self.machine()
        tree = code_tree(machine.root / "tree", NEW, GRID.key.line)
        put(tree / "vm/provision.sh", "LAYOUT_VERSION=3\n")
        self.offer(machine, tree=tree)
        self.refused(machine, "layout in the release file is 3", downloaded=True)

    # --- the machine ---

    def test_not_enough_space(self):
        machine = self.machine(free=1900 * 1024 * 1024)
        self.refused(machine, "not enough free disk space for .*/opt")
        # a small data disk of its own, where the two others have plenty
        machine = self.machine(devices={"/var/lib/cybertron": 2}, frees={2: 350 * 1024 * 1024})
        self.refused(machine, "not enough free disk space for /var/lib/cybertron:")
        self.refused(self.machine(inodes=1000), "more files only")

    def test_space_that_runs_out_during_the_backup(self):
        machine = self.machine()
        database = machine.database

        def snapshot(arguments, beat):
            if arguments[0] == "snapshot":
                machine.free = 1900 * 1024 * 1024
            return database(arguments, beat)
        machine.database = snapshot
        self.refused(machine, "not enough free disk space", downloaded=True)

    def test_a_backup_that_fails(self):
        machine = self.machine(helper_errors={"snapshot": ("The copy of the database is damaged.", "row 7 missing")})
        self.refused(machine, r"\AThe copy of the database is damaged\. Nothing", downloaded=True)
        self.assert_detail(machine, "row 7 missing")
        for error, expected in ((OSError(errno.ENOSPC, "No space left on device"), "The disk of the grid machine is full"),
                                (OSError(errno.EIO, "Input/output error"), "There was an unexpected error on the grid machine"),
                                (ValueError("a mistake in the updater"), "There was an unexpected error on the grid machine")):
            with self.subTest(error):
                machine = self.machine()
                with mock.patch.object(machine.module.shutil, "copytree", side_effect=error):
                    self.refused(machine, expected, downloaded=True)
                self.assert_detail(machine, r"\b%s: .*%s" % (type(error).__name__, error.args[-1]))

    def test_a_disk_that_is_full_is_called_that(self):
        """However it is reported: for a whole folder, and by SQLite."""
        machine = self.machine()
        shutil_copy, count = machine.module.shutil.copy2, []

        def copy(source, target, **options):
            count.append(source)
            if len(count) > 2:
                raise OSError(errno.ENOSPC, "No space left on device", str(target))
            return shutil_copy(source, target, **options)
        copytree = machine.module.shutil.copytree

        def whole_folder(source, target, *more, **options):     # it calls itself for what is in there, with ``more``
            return copytree(source, target, *more, **options, **({} if more else {"copy_function": copy}))
        with mock.patch.object(machine.module.shutil, "copytree", whole_folder):
            self.refused(machine, r"\AThe disk of the grid machine is full\. Nothing", downloaded=True)
        self.assertGreater(len(count), 2)
        self.assert_detail(machine, r"\bError: .*\[Errno 28\]")
        with contextlib.closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("PRAGMA page_size=512")
            connection.execute("CREATE TABLE t(x)")
            connection.execute("PRAGMA max_page_count=3")
            with self.assertRaises(sqlite3.OperationalError) as caught:
                connection.execute("INSERT INTO t VALUES(zeroblob(5000))")
            with contextlib.closing(sqlite3.connect(":memory:")) as source, \
                    self.assertRaises(sqlite3.OperationalError) as copying:     # as snapshot() does it
                source.execute("PRAGMA page_size=512")
                source.execute("CREATE TABLE t AS SELECT zeroblob(5000)")
                source.commit()
                source.backup(connection)
        for error in (caught.exception, copying.exception):
            self.assertEqual(machine.module.in_words(error),
                             ("The disk of the grid machine is full.", "OperationalError: database or disk is full"))

    def test_a_damaged_description_of_this_installation(self):
        machine = self.machine()
        put(machine.root / "opt/cybertron/vm/release.json", "{")
        self.refused(machine, r"\Avm/release\.json cannot be read\. Nothing was changed")
        self.assert_detail(machine, r"\bJSONDecodeError: ")

    def test_an_error_of_the_installer_that_is_a_command(self):
        machine = self.machine(provision_error={NEW: "after"})

        def provision(tree, options, seconds, line, original=machine.provision):
            return original(tree, options, seconds, lambda text: line(text.replace(
                "the disk is full", "provisioning failed at line 1333 (exit 73): systemd-tmpfiles --create /etc/tmpfiles.d/x.conf")))
        machine.provision = provision
        status = machine.upgrade()
        self.assertEqual(status["state"], "rolled_back")
        self.assertRegex(status["message"], r"\AThe installation failed\. The previous version 0\.2\.0 and its data were restored\.")
        self.assert_detail(machine, r"provisioning failed at line 1333 \(exit 73\): systemd-tmpfiles")

    def test_details_of_the_upgrade_before(self):
        """They are not those of the next one."""
        machine = self.machine(helper_errors={"snapshot": ("No.", "a reason")})
        self.assertEqual(self.refused(machine, "No", downloaded=True)["details"], ["a reason"])
        machine.helper_errors = {}
        status = machine.upgrade()
        self.assertEqual((status["state"], status["details"]), ("done", []))

    def test_a_damaged_database_is_noticed_before_anything_is_changed(self):
        machine = self.machine()
        database = machine.root / DATA / "grid.db"
        for name in ("grid.db-wal", "grid.db-shm"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(machine.root / DATA / name)
        raw = bytearray(database.read_bytes())
        raw[4096 * 3:4096 * 12] = os.urandom(4096 * 9)
        database.write_bytes(raw)
        before = picture(machine.root, *SYSTEM)
        status = machine.upgrade()
        self.assertEqual((status["state"], machine.provision_runs), ("failed", []))
        self.assertEqual(picture(machine.root, *SYSTEM), before)

    def test_requests_that_make_no_sense(self):
        for text in (None, "", "[]", "{}", '{"tag": "v1"}', '{"tag": "../../x"}', '{"tag": ["v0.3.0"]}'):
            machine = self.machine()
            if text is not None:
                put(machine.root / STATE / "request.json", text)
            self.assertEqual(machine.updater().upgrade(), 1)
            self.assertFalse((machine.root / STATE / "status.json").exists())
            self.assertIsNone(machine.marker())

    def test_leftovers_of_an_earlier_run_are_removed(self):
        machine = self.machine()
        for name in ("cybertron.new.123", "cybertron.old.7", "cybertron.failed", "cybertron.prev.tmp"):
            put(machine.root / "opt" / name / "file", "x")
        put(machine.root / "opt/cybertron.new.mine/file", "not ours")
        machine.upgrade()
        self.assertEqual(sorted(os.listdir(machine.root / "opt")), ["cybertron", "cybertron.new.mine", "cybertron.prev"])


class RollbackTests(UpdateCase):
    def test_a_server_that_does_not_answer(self):
        machine = self.machine(broken={NEW})
        status = self.rolled_back(machine, r"did not answer within 90 seconds")
        self.assertEqual(machine.version(), OLD)
        self.assertEqual(self.messages(machine), ["from before the upgrade"])
        self.assertEqual(machine.server_starts, [(NEW, False, False), (OLD, False, False)])
        self.assertRegex(status["message"], r"\AThe new version did not work\. The server did not answer within 90 seconds\. The "
                                            r"previous version 0\.2\.0 and its data were restored\. Your data is as it was at "
                                            r"2027-02-01 12:\d\d UTC, just before the upgrade\. Changes made after that were lost\.\Z")
        self.assertEqual(machine.provision_runs[1], ("/opt/cybertron/vm/provision.sh", ["--browser", "chromium", "--skip-packages"]))
        # the newer database is kept until the next upgrade, and where that is only the details say
        self.assertEqual(status["details"], ["The newer database is kept in /var/lib/cybertron/update/replaced until the next upgrade."])
        self.assert_detail(machine, "/var/lib/cybertron/update/replaced")
        kept = machine.root / DATA / "update/replaced/grid.db"
        self.assertIn(("written by the new version",), rows(kept, "SELECT content FROM messages"))

    def test_every_file_of_the_table_comes_back(self):
        """The test machine really changes them all. Otherwise the comparison above would prove nothing."""
        machine = self.machine(broken={NEW})
        before = picture(machine.root, *SYSTEM)
        changed = {}
        go_back = machine.module.Updater.roll_back

        def look(updater, reason):
            after = picture(machine.root, *SYSTEM)
            changed.update({name: after.get(name) for name in set(before) | set(after) if before.get(name) != after.get(name)})
            go_back(updater, reason)
        with mock.patch.object(machine.module.Updater, "roll_back", look):
            machine.upgrade()
        for name in ("etc/cybertron/cybertron.env", "etc/cybertron/setup-token", "etc/cybertron/allow-no-sandbox", "etc/wsl.conf",
                     "etc/binfmt.d/WSLInterop.conf", "etc/apparmor.d/cybertron-new-profile", *POLICIES, *REWRITTEN,
                     "etc/systemd/system/cybertron-extra.service", "etc/systemd/system/ssh.service.d/cybertron.conf",
                     "etc/systemd/system/multi-user.target.wants/cybertron-extra.service"):
            self.assertIn(name, changed)
        self.assert_restored(machine, before)

    def test_absent_files_and_other_kinds_of_files(self):
        """The layout record, the browser and the two marker files in /etc/cybertron, present and absent."""
        machine = self.machine(broken={NEW})
        etc = machine.root / "etc"
        os.unlink(etc / "cybertron/browser")
        os.unlink(machine.root / "usr/bin/chromium")
        put(etc / "cybertron/allow-wsl-host-access", "")

        def change():
            put(etc / "cybertron/layout", "9\n")
            put(etc / "cybertron/browser", "/usr/bin/other\n")
            os.unlink(etc / "cybertron/allow-wsl-host-access")
            os.unlink(etc / "systemd/system/multi-user.target.wants/cybertron.service")
            os.unlink(etc / "sudoers.d/cybertron")
            (etc / "sudoers.d/cybertron").mkdir()
        machine.during_provision = change
        original = machine.provision

        def provision(tree, options, seconds, line):
            if "--skip-packages" in options:
                return original(tree, options, seconds, line)
            with mock.patch.dict(REWRITTEN):
                del REWRITTEN["etc/sudoers.d/cybertron"]
                return original(tree, options, seconds, line)
        machine.provision = provision
        self.rolled_back(machine)
        self.assertEqual(machine.provision_runs[0][1][:3], ["--browser", "none", "--wsl-keep-windows-drives"])
        self.assertEqual(machine.provision_runs[1][1], ["--browser", "none", "--wsl-keep-windows-drives", "--skip-packages"])

    def test_the_order(self):
        """Nothing of Cybertron runs while its files are changed, and the old script finds its own layout."""
        machine = self.machine(broken={NEW})
        layouts = []
        original = machine.provision
        machine.provision = lambda *given: (layouts.append((machine.root / "etc/cybertron/layout").read_text()), original(*given))[1]
        machine.during_provision = lambda: put(machine.root / "etc/cybertron/layout", "9\n")
        machine.upgrade()
        log = machine.log
        steps = [log.index("systemctl stop cybertron-firewall-check.timer"), log.index("systemctl stop cybertron.service"),
                 log.index("database restore"), log.index("systemctl stop cybertron-extra.service"), log.index("visudo -c"),
                 log.index("dpkg --force-confdef --force-confold --configure -a"), log.index("nft delete table ip6 cybertron_new")]
        self.assertEqual(steps, sorted(steps))
        self.assertEqual(layouts, ["2\n", "2\n"])
        self.assertEqual(machine.tables, ["inet cybertron", "ip filter"])

    def test_the_firewall_was_missing_for_a_moment(self):
        """Something had flushed it when the backup was made. It is no table of the new version, and without it the
        programs could reach each other."""
        for attributes, state in (({"broken": {NEW}}, "rolled_back"), ({"provision_error": {NEW: "before"}}, "failed")):
            with self.subTest(state):
                machine = self.machine(tables=["ip filter"], **attributes)
                original = machine.provision
                machine.provision = lambda *given: (machine.start("cybertron-firewall.service"), original(*given))[1]
                self.assertEqual(machine.upgrade()["state"], state)
                self.assertIn("inet cybertron", machine.tables)

    def test_profiles_that_only_the_new_version_has(self):
        machine = self.machine(broken={NEW})
        (machine.root / "sys/kernel/security/apparmor").mkdir(parents=True)
        machine.upgrade()
        self.assertIn("apparmor_parser -R /etc/apparmor.d/cybertron-new-profile", machine.log)

    def test_failures_before_the_code_is_replaced(self):
        """Not a rollback: the new version never ran. The server and the programs go on, and so does the data."""
        machine = self.machine(provision_error={NEW: "before"})

        def provision(tree, options, seconds, line, original=machine.provision):
            with contextlib.closing(sqlite3.connect(machine.root / DATA / "grid.db")) as connection, connection:
                connection.execute("INSERT INTO messages(program_id, content) VALUES(1, 'meanwhile')")
            return original(tree, options, seconds, line)
        machine.provision = provision
        status = self.rolled_back(machine, r"The installation failed: no network\. Cybertron 0\.2\.0 is still installed, and your "
                                           r"data was not changed", "failed")
        self.assertEqual(self.messages(machine), ["from before the upgrade", "meanwhile"])
        self.assertEqual((machine.server_starts, len(machine.provision_runs)), ([], 1))
        self.assertEqual([text for text in machine.log if re.match("systemctl (stop|restart|start) ", text)], [])
        self.assertIn("dpkg --force-confdef --force-confold --configure -a", machine.log)
        self.assertEqual((status["warnings"], status["details"]), ([], []))

    def test_an_installation_that_hangs(self):
        machine = self.machine(provision_error={NEW: "hang"})
        self.rolled_back(machine, "did not finish within 60 minutes", "failed")

    def test_failures_after_the_code_is_replaced(self):
        machine = self.machine(provision_error={NEW: "after"})
        self.rolled_back(machine, "The installation failed: the disk is full")
        self.assertEqual(machine.server_starts, [(OLD, False, False)])

    def test_everything_that_counts_as_not_healthy(self):
        def stops_again(machine):
            def sleep(seconds):
                machine.ticks += seconds
                if seconds == machine.module.STAY_SECONDS and machine.version() == NEW:
                    machine.start("cybertron.service")
            machine.sleep = sleep

        def no_firewall(machine):
            machine.failing = {}
            start = machine.start
            machine.start = lambda unit: (start(unit), machine.units.update(
                {"cybertron-firewall.service": "failed" if machine.version() == NEW else "active"}))

        def not_restarted(machine):
            start = machine.start
            machine.start = lambda unit: None if machine.version() == NEW and unit == "cybertron.service" else start(unit)

        def other_version(machine):
            start = machine.start
            machine.start = lambda unit: (start(unit), machine.version() == NEW and put(
                machine.root / "opt/cybertron/VERSION.json", '{"version": "0.3.1"}'))

        for change, expected in ((stops_again, "stopped again"), (no_firewall, "firewall rules could not be loaded"),
                                 (not_restarted, "was not restarted"), (other_version, "Version 0.3.0 is not in place")):
            with self.subTest(change.__name__):
                machine = self.machine()
                change(machine)
                self.rolled_back(machine, expected)

    def test_a_full_disk(self):
        """Even the marker cannot be written until the space that was set aside is free again."""
        def fill(machine):
            write, full = machine.module.write_file, []

            def write_file(path, *rest):
                if full and (machine.root / STATE / "reserve").exists():
                    raise OSError(errno.ENOSPC, "No space left on device")
                write(path, *rest)
            return full, mock.patch.object(machine.module, "write_file", write_file)

        # provision.sh fails because of it, or the updater itself right after it
        for error, expected, detail in (({NEW: "after"}, "the disk is full", "/update/replaced"),
                                        ({}, "The disk of the grid machine is full", r"OSError: .*No space left on device")):
            with self.subTest(expected):
                machine = self.machine(provision_error=error)
                full, patch = fill(machine)
                machine.during_provision = lambda: full.append(True)
                with patch:
                    self.rolled_back(machine, expected)
                self.assertTrue(full)
                self.assert_detail(machine, detail)
        # after the health check nothing is rolled back any more, and the upgrade still comes to its end
        machine = self.machine()
        full, patch = fill(machine)
        answer = machine.answer
        machine.answer = lambda *where: (full.append(True), answer(*where))[1]
        with patch:
            self.assertEqual(machine.upgrade()["state"], "done")
        self.assertTrue(full)
        self.assert_clean(machine)

    def test_leftovers_that_cannot_be_deleted(self):
        """They keep no upgrade from its end: everything else works by then. The next one does not begin with them."""
        for state, name, attributes in (("done", "staging", {}), ("rolled_back", "cybertron.failed", {"broken": {NEW}}),
                                        ("rolled_back", "backup", {"broken": {NEW}}),
                                        ("failed", "cybertron.prev", {"provision_error": {NEW: "before"}})):
            with self.subTest(name):
                machine = self.machine(**attributes)
                remove = machine.module.remove

                def fails(path):
                    if path.name == name and os.path.lexists(path) and machine.provision_runs:
                        raise OSError(errno.EIO, "Input/output error")
                    remove(path)
                with mock.patch.object(machine.module, "remove", fails):
                    self.assertEqual(machine.upgrade()["state"], state)
                    self.assertIsNone(machine.marker())
                    self.assertEqual(machine.units["cybertron.service"], "active")
                    if state != "done":
                        status = machine.upgrade()
                        self.assertEqual(status["state"], "failed")
                        self.assertIn("There was an unexpected error on the grid machine.", status["message"])
                        self.assert_plain(status)
                        self.assert_detail(machine, "OSError: .*Input/output error")
                        self.assertIsNone(machine.marker())
                if state != "done":
                    machine.broken, machine.provision_error = set(), {}
                    self.assertEqual(machine.upgrade()["state"], "done")

    def test_the_trust_root_stays_as_it_was(self):
        machine = self.machine(broken={NEW})
        self.assertNotIn("changed during the upgrade", "".join(self.rolled_back(machine)["warnings"]))
        machine = self.machine(broken={NEW})
        machine.during_provision = lambda: put(
            machine.root / "usr/local/lib/cybertron-update/0.2.0/release-signers", "# somebody else\n")
        self.assertIn("have changed during the upgrade", "".join(machine.upgrade()["warnings"]))

    # --- the old version itself ---

    def test_an_old_installation_that_fails(self):
        machine = self.machine(broken={NEW}, provision_error={OLD: "before"})
        status = machine.upgrade()
        self.assertEqual((status["state"], machine.version()), ("rolled_back", OLD))
        self.assertTrue([text for text in status["warnings"] if "was started directly" in text and "no network" in text])
        for text in ("restart cybertron-firewall.service", "restart cybertron.service",
                     "try-restart cybertron-programd@*.service", "start cybertron-firewall-check.timer"):
            self.assertIn("systemctl " + text, machine.log)
        self.assertEqual(machine.units["cybertron-firewall-check.timer"], "active")
        self.assert_plain(status)

    def test_services_of_the_old_version_that_do_not_start(self):
        machine = self.machine(broken={NEW}, provision_error={OLD: "before"},
                               failing={"systemctl try-restart": 1, "systemctl start cybertron-firewall-check": 5})
        status = machine.upgrade()
        self.assertEqual(status["state"], "rolled_back")
        self.assert_plain(status)
        self.assertEqual(status["warnings"].count("Not every service of Cybertron could be started."), 1)
        self.assertFalse([text for text in status["warnings"] if "systemctl" in text])
        self.assert_detail(machine, r"systemctl try-restart cybertron-programd@\*\.service failed \(exit 1\)")
        self.assert_detail(machine, r"systemctl start cybertron-firewall-check\.timer failed \(exit 5\)")

    def test_an_old_installation_with_another_layout_is_not_started(self):
        machine = self.machine(broken={NEW})
        provision = machine.root / "opt/cybertron/vm/provision.sh"
        provision.write_text(provision.read_text().replace("LAYOUT_VERSION=2", "LAYOUT_VERSION=1"))
        status = machine.upgrade()
        self.assertEqual((status["state"], len(machine.provision_runs)), ("rolled_back", 1))
        self.assertTrue([text for text in status["warnings"] if "version 0.2.0 needs 1" in text], status)
        self.assertEqual(machine.server_starts[-1], (OLD, False, False))

    def test_an_old_version_that_does_not_work_either(self):
        machine = self.machine(broken={NEW, OLD})
        status = machine.upgrade()
        self.assertEqual(status["state"], "rollback_failed")
        self.assertIn("sudo bash /opt/cybertron/vm/provision.sh --skip-packages", status["message"])
        self.assertIn("Changes made after that were lost", status["message"])
        self.assertIsNone(machine.marker())         # final: a later start does not restore the snapshot again
        self.assertTrue((machine.root / "opt/cybertron.failed").exists())
        self.assertEqual(self.messages(machine), ["from before the upgrade"])

    def test_the_old_version_is_gone(self):
        """Somebody deleted it, or put something else there: the other version is not put back by mistake."""
        for replace in (False, True):
            with self.subTest(replace):
                machine = self.machine(broken={NEW})

                def change():
                    shutil.rmtree(machine.root / "opt/cybertron.prev")
                    if replace:
                        put(machine.root / "opt/cybertron.prev/VERSION.json", '{"version": "0.1.0"}')
                machine.during_provision = change
                status = machine.upgrade()
                self.assertEqual((status["state"], machine.version()), ("rollback_failed", NEW))
                self.assertIn("The old version is not there any more", status["message"])
                self.assert_plain(status)
                self.assert_detail(machine, "not in /opt/cybertron.prev any more")
                self.assertIn("written by the new version", self.messages(machine))     # it keeps its own data
                self.assertEqual([start[0] for start in machine.server_starts], [NEW, NEW])     # it was stopped, and started again
                self.assertIsNone(machine.marker())

    def test_a_warning_when_packages_are_not_complete(self):
        machine = self.machine(broken={NEW}, failing={"dpkg --force": 1})
        status = self.rolled_back(machine)
        self.assertTrue([text for text in status["warnings"] if "dpkg --configure -a" in text])

    def test_system_files_that_cannot_be_put_back(self):
        """One sentence for all of them. Which ones, and why, is a detail."""
        machine = self.machine(broken={NEW})
        restore = machine.module.restore_system_file

        def fails(folder, entry):
            if entry["path"].startswith("/etc/systemd/"):
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return restore(folder, entry)
        with mock.patch.object(machine.module, "restore_system_file", fails):
            status = machine.upgrade()
        self.assertEqual(status["state"], "rolled_back")
        self.assert_plain(status)
        self.assertEqual(status["warnings"].count("Some system files could not be put back to the way they were before the upgrade."), 1)
        self.assert_detail(machine, r"/etc/systemd/system/cybertron\.service could not be restored: PermissionError: .*not permitted")

    def test_settings_that_the_new_version_damaged(self):
        machine = self.machine()
        machine.during_provision = lambda: put(machine.root / "etc/cybertron/cybertron.env", "CYBERTRON_PORT=many\n")
        self.rolled_back(machine, r"\AThe new version did not work\. The settings of the server cannot be read\. The previous version")
        self.assert_detail(machine, r"/etc/cybertron/cybertron\.env cannot be read: ValueError: .*many")

    def test_an_installation_that_cannot_be_started(self):
        machine = self.machine()
        with mock.patch.object(machine, "provision", side_effect=FileNotFoundError(errno.ENOENT, "No such file", "/bin/bash")):
            self.rolled_back(machine, r"\AThe installation could not be started\. There was an unexpected error on the grid "
                                      r"machine\. Cybertron 0\.2\.0 is still installed", "failed")
        self.assert_detail(machine, "FileNotFoundError: .*/bin/bash")


class Web:
    """The server of the grid as the health check sees it: on a real port, and each version answers in its own way."""

    def __init__(self, test, machine, answers):
        self.machine, self.answers, self.asked = machine, answers, []
        machine.module.ANSWER_SECONDS = 2
        real, web = machine.module.Machine(), self
        real.ANSWER_LIMIT = 0.3

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                version = machine.version()
                web.asked.append((version, self.path))
                answer = answers.get(version, 200)
                if answer == "nothing":
                    time.sleep(0.5)             # longer than the updater waits for one answer
                elif answer != "closed":
                    self.send_response(answer)
                    self.end_headers()

            def log_message(self, *given):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        for clean_up in (thread.join, server.server_close, server.shutdown):        # the last one is called first
            test.addCleanup(clean_up)
        machine.answer = lambda host, port: (test.assertEqual((host, port), ("127.0.0.1", 7717)),
                                             real.answer(host, server.server_address[1]))[1]


class FailedHealthCheckTests(UpdateCase):
    """A release that is signed, downloads, and installs without an error, and then does not work."""

    def assert_old_version_works(self, machine):
        self.assertEqual(machine.version(), OLD)
        for unit in ("cybertron.service", "cybertron-firewall.service", "cybertron-firewall-check.timer",
                     "cybertron-programd@scout.service", "cybertron-desktop@scout.service"):
            self.assertEqual(machine.units[unit], "active", unit)
        self.assertEqual(machine.tables, ["inet cybertron", "ip filter"])
        self.assertEqual(self.messages(machine), ["from before the upgrade"])
        self.assertEqual(self.sessions(machine), {"one", "two"})
        self.assertEqual(os.readlink(machine.root / "usr/local/lib/cybertron-update/current"), OLD)

    def test_a_server_that_runs_and_does_not_answer_as_it_should(self):
        """systemd calls it active all the time. Only the question to it shows that something is wrong."""
        for answer in (500, 503, 404, 302, 403, "closed", "nothing"):
            with self.subTest(answer):
                machine = self.machine()
                web = Web(self, machine, {NEW: answer})
                status = self.rolled_back(machine, r"\AThe new version did not work\. The server did not answer within 2 seconds\. The "
                                                   r"previous version 0\.2\.0 and its data were restored\. Your data is as it was at ")
                self.assertEqual(status["warnings"], ["a warning of 0.3.0", "a warning of 0.2.0"])
                self.assert_old_version_works(machine)
                self.assertEqual({asked for asked in web.asked}, {(NEW, "/api/auth"), (OLD, "/api/auth")})
                self.assertGreaterEqual(web.asked.count((NEW, "/api/auth")), 3)     # it got its time
                self.assertEqual([script for script, _ in machine.provision_runs],
                                 ["/%sstaging/tree/cybertron-mac-%s/vm/provision.sh" % (STATE, TAG), "/opt/cybertron/vm/provision.sh"])
                self.assertEqual(machine.server_starts, [(NEW, False, False), (OLD, False, False)])
                self.assertNotIn("committing", (machine.root / STATE / "update.log").read_text())

    def test_every_other_reason(self):
        """The server answers, and something else is wrong. test_everything_that_counts_as_not_healthy has the same for
        the files; here it is whether the grid works again, and whether the log says which step found it."""
        def ends_later(machine):
            sleep = machine.sleep

            def sleeping(seconds):
                sleep(seconds)
                if seconds == machine.module.STAY_SECONDS and machine.version() == NEW:
                    machine.units["cybertron.service"] = "failed"
            machine.sleep = sleeping

        def no_rules(machine):
            start = machine.start

            def starting(unit):
                start(unit)
                if unit == "cybertron-firewall.service":
                    machine.units[unit] = "failed" if machine.version() == NEW else "active"
            machine.start = starting

        for change, reason in ((ends_later, "The server stopped again after it had started."),
                               (no_rules, "The firewall rules could not be loaded.")):
            with self.subTest(change.__name__):
                machine = self.machine()
                web = Web(self, machine, {})
                change(machine)
                status = self.rolled_back(machine, re.escape("The new version did not work. " + reason))
                self.assertIn((NEW, "/api/auth"), web.asked)
                self.assert_old_version_works(machine)
                log = (machine.root / STATE / "update.log").read_text()
                states = re.findall(r"state: (\w+)", log)
                self.assertEqual(states, ["preflight", "downloading", "verifying", "backing_up", "installing", "checking"])
                self.assertIn(reason, log)
                self.assertEqual(status["tag"], TAG)

    def test_again_and_then_a_better_release(self):
        """What a failed check leaves behind is in the way of neither the same release nor the next one."""
        machine = self.machine()
        web = Web(self, machine, {NEW: 500})
        for _ in range(2):
            self.rolled_back(machine, "did not answer")
            self.assert_old_version_works(machine)
        self.offer(machine, "0.3.1", tree=code_tree(machine.root / "tree", "0.3.1", GRID.key.line))
        status = machine.upgrade("v0.3.1")
        self.assertEqual((status["state"], machine.version(), status["from_version"]), ("done", "0.3.1", OLD), status)
        self.assertEqual(self.messages(machine), ["from before the upgrade", "written by the new version"])
        self.assertEqual(web.asked[-1], ("0.3.1", "/api/auth"))
        self.assertEqual(os.readlink(machine.root / "usr/local/lib/cybertron-update/current"), "0.3.1")
        self.assert_clean(machine)

    def test_the_old_version_does_not_answer_either(self):
        """That is said, with the way out. It is not called restored."""
        machine = self.machine()
        Web(self, machine, {NEW: 500, OLD: 500})
        status = machine.upgrade()
        self.assertEqual((status["state"], machine.version()), ("rollback_failed", OLD))
        self.assertRegex(status["message"], r"\AThe new version did not work\. .* The old version 0\.2\.0 was put back, but does not "
                                            r"work: The server did not answer within 2 seconds\. .* Run: sudo bash /opt/cybertron/vm/")
        self.assertEqual(self.messages(machine), ["from before the upgrade"])


class SecurityRuleTests(UpdateCase):
    """What keeps programs from logging in over ssh. Without it everything works, so only a message would show that it is
    gone. The provision.sh of the old version in these tests deletes it when ``sshd -t`` fails, for whatever reason."""

    REFUSES = "/etc/ssh/sshd_config: line 7: Bad configuration option: Bogus"
    PUT_BACK = "The installation of the old version had removed a security rule. It was put back."
    MISSING = "A security rule is missing on the grid machine. "

    def about_ssh(self, status):
        """What the updater says. The old provision.sh has a line of its own about it ("removing it")."""
        return [text for text in status["warnings"] if ("ssh" in text or "security rule" in text) and "removing it" not in text]

    def after_the_new_version(self, machine, change):
        """Something happens to the machine between the two installations."""
        original = machine.provision

        def provision(tree, options, seconds, line):
            if machine.provision_runs[1:]:
                change()
            return original(tree, options, seconds, line)
        machine.provision = provision

    def test_nobody_has_logged_in_since_the_machine_was_started(self):
        """Then /run/sshd is not there, and ``sshd -t`` fails."""
        machine = self.machine(broken={NEW})
        machine.before_restart = lambda: shutil.rmtree(machine.root / "run", True)
        status = self.rolled_back(machine)              # compares the rule too
        self.assertTrue((machine.root / SSH_RULE).exists())
        self.assertEqual(self.about_ssh(status), [])
        self.assertEqual(oct((machine.root / "run/sshd").stat().st_mode & 0o777), "0o755")
        # the same without that folder: this machine really deletes the rule
        machine = self.machine(broken={NEW})
        machine.before_restart = lambda: shutil.rmtree(machine.root / "run", True)
        with mock.patch.object(machine.module.Updater, "prepare_sshd"), mock.patch.object(machine.module.Updater, "secure"):
            self.assertEqual(machine.upgrade()["state"], "rolled_back")
        self.assertFalse((machine.root / SSH_RULE).exists())

    def test_a_rule_that_the_old_installation_deleted_comes_back(self):
        """sshd had refused for a moment, and accepts everything again."""
        machine = self.machine(broken={NEW})
        self.after_the_new_version(machine, lambda: setattr(machine, "sshd_says", self.REFUSES))
        secure = machine.module.Updater.secure
        with mock.patch.object(machine.module.Updater, "secure",
                               lambda updater, rules: (setattr(machine, "sshd_says", ""), secure(updater, rules))):
            status = self.rolled_back(machine)
        self.assertEqual(self.about_ssh(status), [self.PUT_BACK])
        self.assert_detail(machine, r"/etc/ssh/sshd_config\.d/50-cybertron\.conf was missing or empty")
        self.assertEqual(machine.log.count("systemctl reload ssh.service"), 1)

    def test_an_ssh_server_that_does_not_take_it_over(self):
        machine = self.machine(broken={NEW}, failing={"systemctl reload ssh.service": 1})
        machine.before_restart = lambda: machine.version() == OLD and os.unlink(machine.root / SSH_RULE)
        status = self.rolled_back(machine)
        self.assertEqual(len(self.about_ssh(status)), 2)
        self.assertIn("sudo systemctl restart ssh", self.about_ssh(status)[1])
        self.assert_detail(machine, r"systemctl reload ssh\.service failed \(exit 1\)")

    def test_an_ssh_server_that_refuses_its_configuration(self):
        """Nobody can log in then, which is the safe side. The rule stays, and the page says what to do. ``drops`` is empty
        when the old version is one that ends instead of deleting the rule: then its services are started directly."""
        for drops in ({OLD}, set()):
            with self.subTest(drops):
                machine = self.machine(broken={NEW}, drops_ssh_rule=drops)
                self.after_the_new_version(machine, lambda: setattr(machine, "sshd_says", self.REFUSES))
                status = self.rolled_back(machine)
                *before, refused = self.about_ssh(status)
                self.assertRegex(refused, r"cannot start as it is\. .* stays in place\. Repair this before the machine "
                                          r"is restarted, .*sudo sshd -t")
                if drops:
                    self.assertEqual(before, [self.PUT_BACK])
                else:
                    self.assertRegex("".join(before), r"\AThe old version was started directly, .* does not accept its configuration\.\Z")
                self.assertNotIn("Bogus", "".join(status["warnings"]))
                self.assert_detail(machine, r"sshd -t failed \(exit 255\): .*line 7: Bad configuration option: Bogus")
                self.assertNotIn("systemctl reload ssh.service", machine.log)
                self.assertEqual(machine.units["cybertron.service"], "active")

    def test_the_new_version_finds_such_a_configuration(self):
        """Its installation ends before it changes anything, and the old version goes on, with the rule."""
        machine = self.machine(sshd_says=self.REFUSES)
        status = self.rolled_back(machine, r"\AThe installation failed: the ssh server of this machine does not accept its configuration\. "
                                           r"Cybertron 0\.2\.0 is still installed, and your data was not changed\.\Z", "failed")
        self.assertEqual((len(machine.provision_runs), machine.server_starts), (1, []))
        self.assertEqual(len(self.about_ssh(status)), 1)
        self.assertIn("stays in place", self.about_ssh(status)[0])
        # and when it happens while the new version is being installed
        machine = self.machine()
        machine.during_provision = lambda: setattr(machine, "sshd_says", self.REFUSES)
        status = self.rolled_back(machine, r"\AThe installation failed: the ssh server of this machine .*\. The previous version 0\.2\.0")
        self.assertEqual(len(machine.provision_runs), 2)
        self.assertEqual(self.about_ssh(status)[0], self.PUT_BACK)

    def test_other_rules_and_other_changes(self):
        """The one for polkit as well, and a file that is there but empty."""
        machine = self.machine(broken={NEW})
        rules = ("etc/polkit-1/rules.d/49-cybertron.rules", SSH_RULE)

        def change():
            if machine.version() == OLD:
                os.unlink(machine.root / rules[0])
                put(machine.root / rules[1], "")
        machine.before_restart = change
        status = self.rolled_back(machine)
        self.assertEqual(self.about_ssh(status), [self.PUT_BACK])
        for name in rules:
            self.assert_detail(machine, re.escape("/%s was missing or empty" % name))

    def test_a_rule_that_cannot_be_put_back(self):
        machine = self.machine(broken={NEW})
        machine.before_restart = lambda: machine.version() == OLD and os.unlink(machine.root / SSH_RULE)
        restore = machine.module.restore_system_file

        def fails(folder, entry):
            if entry["path"] == "/" + SSH_RULE and len(machine.provision_runs) == 2:
                raise OSError(errno.EIO, "Input/output error")
            return restore(folder, entry)
        with mock.patch.object(machine.module, "restore_system_file", fails):
            status = machine.upgrade()
        self.assertEqual(status["state"], "rolled_back")
        self.assert_plain(status)
        told, = self.about_ssh(status)
        self.assertTrue(told.startswith(self.MISSING), told)
        self.assert_detail(machine, r"50-cybertron\.conf could not be restored: OSError: .*Input/output error")

    def test_a_rule_that_was_missing_before_the_upgrade(self):
        """Deleted by an earlier version, for example. The one that the new version made is not taken away again, and when
        there is none, nobody says that it is in place."""
        machine = self.machine(provision_error={OLD: "after"}, broken={NEW})        # the old one does not get as far as its rule
        os.unlink(machine.root / SSH_RULE)
        status = machine.upgrade()
        self.assertEqual((status["state"], machine.version()), ("rolled_back", OLD))
        self.assertIn(NEW, (machine.root / SSH_RULE).read_text())
        self.assertEqual(self.about_ssh(status), [])

        machine = self.machine(sshd_says=self.REFUSES)
        os.unlink(machine.root / SSH_RULE)
        missing, refused = self.about_ssh(self.rolled_back(machine, state="failed"))
        self.assertTrue(missing.startswith(self.MISSING), missing)
        self.assertRegex(refused, r"cannot start as it is\. Repair this before")

    def test_what_the_old_installation_wrote_is_not_replaced(self):
        """The backup can have the worse one: emptied by a power loss, or switched off by somebody."""
        for content in ("", "# DenyGroups cybertron-programs\n"):
            with self.subTest(content):
                machine = self.machine(broken={NEW})
                put(machine.root / SSH_RULE, content)
                status = machine.upgrade()
                self.assertEqual(status["state"], "rolled_back")
                self.assertEqual((machine.root / SSH_RULE).read_text(), "%s by %s\n" % (SSH_RULE, OLD))
                self.assertEqual(self.about_ssh(status), [])

    def test_a_rollback_that_is_interrupted_at_its_very_end(self):
        """The backup is deleted, the marker is not, and the old provision.sh runs once more."""
        machine = self.machine(broken={NEW})
        before = picture(machine.root, *SYSTEM)
        self.after_the_new_version(machine, lambda: setattr(machine, "sshd_says", self.REFUSES))
        with mock.patch.object(machine.module.Updater, "finish", side_effect=Crash("power")), contextlib.suppress(Crash):
            machine.upgrade()
        self.assertFalse((machine.root / STATE / "backup").exists())
        self.assertEqual(machine.marker()["state"], "rolling_back")
        machine.updater().recover()
        self.assertEqual((machine.status()["state"], len(machine.provision_runs)), ("rolled_back", 3))
        self.assert_restored(machine, before)
        self.assertEqual(self.about_ssh(machine.status())[0], self.PUT_BACK)

    def test_an_ssh_server_that_is_switched_off(self):
        """``chmod -x``: it is not asked, and above all the rollback comes to its end."""
        machine = self.machine(broken={NEW})
        sshd = machine.root / "usr/sbin/sshd"
        sshd.chmod(0o644)
        self.assertEqual(self.about_ssh(self.rolled_back(machine)), [])
        self.assertNotIn("/usr/sbin/sshd -t", machine.log)
        # the real function with such a file, and with one that is empty: an error would end every try of the rollback
        empty = put(machine.root / "usr/sbin/empty", "", 0o755)
        with mock.patch.object(machine.module, "DRY", False):
            for path in (sshd, empty):
                self.assertEqual(machine.module.Machine().run([str(path), "-t"]), (126, "%s cannot be run" % path))

    def test_packages_that_take_the_folder_away(self):
        """A half-installed openssh-server is finished by ``dpkg --configure -a``, and that can stop ssh.service."""
        machine = self.machine(broken={NEW})
        run = machine.run

        def running(command, seconds=120):
            if command[0] == "dpkg" and "--configure" in command:
                shutil.rmtree(machine.root / "run", True)
            return run(command, seconds)
        machine.run = running
        self.assertEqual(self.about_ssh(self.rolled_back(machine)), [])
        self.assertTrue((machine.root / "run/sshd").is_dir())

    def test_a_machine_without_an_ssh_server(self):
        machine = self.machine(broken={NEW}, drops_ssh_rule=set())
        os.unlink(machine.root / "usr/sbin/sshd")
        shutil.rmtree(machine.root / "run")
        self.assertEqual(self.about_ssh(self.rolled_back(machine)), [])
        self.assertFalse((machine.root / "run").exists())
        self.assertNotIn("/usr/sbin/sshd -t", machine.log)


class DatabaseTests(UpdateCase):
    """The snapshot always comes back. Only the kill switch and ended sessions are carried over."""

    def change(self, machine, *statements):
        """After the snapshot, before the rollback."""
        def work():
            with contextlib.closing(sqlite3.connect(machine.root / DATA / "grid.db")) as connection, connection:
                for statement in statements:
                    connection.execute(statement)
        machine.during_provision = work

    def test_the_old_version_could_have_used_the_newer_one(self):
        """It is restored all the same: that is the owner's decision, not a question of need."""
        machine = self.machine(provision_error={NEW: "after"})
        self.change(machine, "INSERT INTO messages(program_id, content) VALUES(1, 'after the snapshot')")
        machine.upgrade()
        self.assertEqual(self.messages(machine), ["from before the upgrade"])
        self.assertEqual(rows(machine.root / DATA / "grid.db", "PRAGMA quick_check"), [("ok",)])

    def test_a_log_next_to_the_newer_database_is_not_replayed(self):
        machine = self.machine(provision_error={NEW: "after"})
        opened = []

        def work():
            connection = sqlite3.connect(machine.root / DATA / "grid.db")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("INSERT INTO messages(program_id, content) VALUES(1, 'only in the log')")
            connection.execute("UPDATE settings SET value='1' WHERE key='kill'")
            connection.commit()
            opened.append(connection)               # the server was killed: the log stays
        machine.during_provision = work
        self.addCleanup(lambda: [connection.close() for connection in opened])
        original = machine.database

        def database(arguments, beat):
            if arguments[0] == "restore":
                self.assertGreater((machine.root / DATA / "grid.db-wal").stat().st_size, 0)
            return original(arguments, beat)
        machine.database = database
        machine.upgrade()
        self.assertEqual(self.messages(machine), ["from before the upgrade"])
        self.assertEqual(self.setting(machine, "kill"), "1")        # which only the log knew

    def test_the_kill_switch(self):
        for before, after, expected in (("0", "0", "0"), ("0", "1", "1"), ("1", "0", "1"), ("1", "1", "1"), ("0", "on", "1")):
            with self.subTest(before=before, after=after):
                machine = self.machine(broken={NEW})
                with contextlib.closing(sqlite3.connect(machine.root / DATA / "grid.db")) as connection, connection:
                    connection.execute("UPDATE settings SET value=? WHERE key='kill'", (before,))
                self.change(machine, "UPDATE settings SET value='%s' WHERE key='kill'" % after)
                machine.upgrade()
                self.assertEqual(self.setting(machine, "kill"), expected)

    def test_a_kill_switch_that_was_never_used(self):
        machine = self.machine(broken={NEW})
        with contextlib.closing(sqlite3.connect(machine.root / DATA / "grid.db")) as connection, connection:
            connection.execute("DELETE FROM settings WHERE key='kill'")
        self.change(machine, "INSERT INTO settings(key, value) VALUES('kill', '1')")
        machine.upgrade()
        self.assertEqual(self.setting(machine, "kill"), "1")

    def test_sessions(self):
        machine = self.machine(broken={NEW})
        self.change(machine, "DELETE FROM sessions WHERE token_hash='one'", "INSERT INTO sessions(token_hash) VALUES('three')")
        machine.upgrade()
        self.assertEqual(self.sessions(machine), {"two"})

    def test_a_newer_database_that_cannot_be_read(self):
        def damage(path):
            path.write_bytes(b"not a database" * 1000)
        for what in (damage, os.unlink):
            with self.subTest(what.__name__):
                machine = self.machine(provision_error={NEW: "after"})

                def work():
                    for name in ("grid.db-wal", "grid.db-shm"):
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(machine.root / DATA / name)
                    what(machine.root / DATA / "grid.db")
                machine.during_provision = work
                status = machine.upgrade()
                self.assertEqual(status["state"], "rolled_back")
                self.assertEqual((self.setting(machine, "kill"), self.sessions(machine)), ("1", set()))
                self.assertEqual(self.messages(machine), ["from before the upgrade"])
                self.assertTrue([text for text in status["warnings"] if "could not be read" in text and "kill" in text], status)
                self.assert_plain(status)
                self.assert_detail(machine, r"The newer database could not be read: \w")

    def test_a_snapshot_that_cannot_be_used(self):
        """The newer data stays, with a warning. An older snapshot is never taken instead."""
        def delete(path):
            os.unlink(path)

        def damage(path):
            with open(path, "r+b") as handle:
                handle.seek(4096)
                handle.write(os.urandom(4096 * 8))

        def other(path):
            shutil.copyfile(path, path.with_name("x"))
            os.replace(path.with_name("x"), path)

        for what, detail in ((delete, "is missing"), (damage, "is damaged: |DatabaseError: "), (other, "not the one that was made for")):
            with self.subTest(what.__name__):
                machine = self.machine(broken={NEW})
                work = machine.root / DATA / "update"
                work.mkdir(mode=0o700)
                shutil.copyfile(machine.root / DATA / "grid.db", work / "previous.db")
                machine.during_provision = lambda: what(work / "snapshot.db")
                status = machine.upgrade()
                self.assertEqual((status["state"], machine.version()), ("rolled_back", OLD))
                self.assertIn("with the data of the newer version", status["message"])
                self.assertTrue([text for text in status["warnings"] if "could not be restored to the time before" in text])
                self.assert_plain(status)
                self.assert_detail(machine, detail)
                self.assertNotIn("update/replaced", "".join(status["details"]))     # nothing was moved there
                self.assertEqual(self.messages(machine), ["from before the upgrade", "written by the new version"])
                self.assertFalse([start for start in machine.server_starts if start[2]])

    def test_a_restore_that_keeps_failing(self):
        machine = self.machine(broken={NEW}, helper_errors={
            "restore": ("There was an unexpected error on the grid machine.", "OSError: Input/output error")})
        status = machine.upgrade()
        self.assertEqual(status["state"], "rolled_back")
        self.assert_plain(status)
        self.assert_detail(machine, "OSError: Input/output error")
        self.assertEqual(self.messages(machine), ["from before the upgrade", "written by the new version"])
        self.assertEqual(machine.log.count("database restore"), 2)
        self.assertIsNone(machine.marker())
        # for whoever wants to do it by hand. The next upgrade deletes it
        self.assertEqual(rows(machine.root / DATA / "update/snapshot.db", "SELECT content FROM messages"),
                         [("from before the upgrade",)])

    def test_a_database_that_is_lost(self):
        """No empty grid in its place: the server stays off, and the next start tries again."""
        machine = self.machine(broken={NEW})
        work, database = machine.root / DATA / "update", machine.root / DATA / "grid.db"

        def lose():
            os.rename(work / "snapshot.db", work / "hidden")
            os.rename(database, work / "hidden-too")
        original = machine.command

        def command(verb, *names):
            if (verb, names) == ("stop", ("cybertron.service",)):
                lose()
            return original(verb, *names)
        machine.command = command
        status = machine.upgrade()
        self.assertEqual((status["state"], status["database"]), ("rollback_failed", "restoring"))
        self.assertIn("The server stays off", status["message"])
        self.assertEqual(machine.marker()["state"], "rolling_back")
        self.assertEqual(machine.server_starts, [(NEW, False, False)])
        machine.command = original
        machine.boot()                                      # still not there
        self.assertEqual(machine.server_starts, [(NEW, False, False)])
        self.assertFalse(database.exists())
        os.rename(work / "hidden", work / "snapshot.db")    # somebody finds it
        machine.boot()
        self.assertEqual(machine.status()["state"], "rolled_back")
        self.assertEqual(self.messages(machine), ["from before the upgrade"])
        self.assertEqual({start[2] for start in machine.server_starts}, {False})

    def test_replaced_files_are_never_overwritten(self):
        machine = self.machine(broken={NEW})
        replaced = machine.root / DATA / "update/replaced"

        def work():
            put(replaced / "grid.db", "somebody put this here")
        machine.during_provision = work
        status = machine.upgrade()
        self.assertEqual(status["state"], "rolled_back")
        self.assertEqual((replaced / "grid.db").read_text(), "somebody put this here")
        self.assertIn(("written by the new version",), rows(replaced / "grid.db.2", "SELECT content FROM messages"))
        self.assertEqual(self.setting(machine, "kill"), "1")        # no telling which files belong together
        self.assertEqual(self.messages(machine), ["from before the upgrade"])

    def test_a_log_is_only_put_back_next_to_its_own_database(self):
        """The copy is in place already, and the record that would say so is lost."""
        machine = self.machine()
        work = machine.root / DATA
        for name in ("grid.db", "grid.db-wal"):
            put(work / "update/replaced" / name, "of the newer one")
        self.assertEqual(machine.module.DatabaseWork().put_back(0), {"state": "kept"})
        self.assertFalse((work / "grid.db-wal").exists())
        self.assertEqual(self.messages(machine), ["from before the upgrade"])
        os.unlink(work / "update/replaced/grid.db")         # interrupted after the log was moved away, and nothing else
        machine.module.DatabaseWork().put_back(0)
        self.assertEqual((work / "grid.db-wal").read_text(), "of the newer one")

    def test_the_next_upgrade_deletes_the_replaced_database(self):
        machine = self.machine(broken={NEW})
        machine.upgrade()
        replaced = machine.root / DATA / "update/replaced"
        self.assertTrue(replaced.exists())
        # not before the new snapshot is good
        machine.helper_errors = {"snapshot": "no"}
        machine.upgrade()
        self.assertTrue(replaced.exists())
        machine.helper_errors, machine.broken = {}, set()
        self.assertEqual(machine.upgrade()["state"], "done")
        self.assertFalse(replaced.exists())

    def test_permissions(self):
        """These files hold the keys of the model providers."""
        machine = self.machine(broken={NEW})
        previous = os.umask(0o077)                      # as the process of the helper has it
        self.addCleanup(os.umask, previous)
        database = machine.database
        modes = {}

        def look(arguments, beat):
            answer = database(arguments, beat)
            for path in (machine.root / DATA / "update").rglob("*"):
                modes[path.name] = path.stat().st_mode & 0o077
            return answer
        machine.database = look
        os.umask(0o077)
        machine.upgrade()
        self.assertEqual((machine.root / DATA / "update").stat().st_mode & 0o777, 0o700)
        self.assertTrue({"snapshot.db", "replaced"} <= set(modes))
        self.assertEqual(modes["snapshot.db"], 0)


if __name__ == "__main__":
    unittest.main()
