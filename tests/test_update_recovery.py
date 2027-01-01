"""The updater after an interruption (SPEC section 12): a crash or a power loss at any moment, then recovery.

``Power`` ends the updater before one chosen change of the file system, database or system, and everything after
it fails too. Nothing in the updater can tell that from a power loss. What is not played here: a disk that loses
what was written but not synced.
"""
from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from release_support import needs_ssh_keygen
from update_support import NEW, OLD, SSH_RULE, TAG, Crash, Grid, picture, put, rows

GRID: Grid | None = None
FOLDER = None


def setUpModule():
    global GRID, FOLDER
    if os.access("/usr/bin/ssh-keygen", os.X_OK):
        FOLDER = tempfile.TemporaryDirectory(prefix="ct-recovery-")
        GRID = Grid(Path(FOLDER.name))


def tearDownModule():
    if FOLDER:
        FOLDER.cleanup()


SYSTEM = ("opt", "etc", "usr")
DATA = "var/lib/cybertron/"
STATE = "var/lib/cybertron-update/"
BEFORE, AFTER = "from before the upgrade", "written by the new version"
FINAL = ("done", "failed", "rolled_back")


class Power:
    """While this is in force, the machine loses its power before change number ``at``. Without it, the changes
    are only counted."""

    CALLS = ("rename", "replace", "unlink", "rmdir", "mkdir", "symlink")

    def __init__(self, machine, at: int | None = None):
        self.machine, self.at = machine, at
        self.off = False
        self.points: list[str] = []
        self.patches = contextlib.ExitStack()

    def step(self, label: str = "command") -> None:
        if not self.off:
            self.points.append(label)
            self.off = len(self.points) - 1 == self.at
        if self.off:
            raise Crash("before change %d, %s" % (len(self.points) - 1, self.points[-1]))

    def __enter__(self) -> Power:
        root = str(self.machine.root)
        for name in self.CALLS:
            def call(*given, _name=name, _original=getattr(os, name), **options):
                path = os.fspath(given[-1] if _name in ("rename", "replace", "symlink") else given[0])
                # "inside": only a name, in a folder that is being deleted, or a temporary file elsewhere
                self.step("%s %s" % (_name, path[len(root):] if path.startswith(root + "/") else "inside"))
                return _original(*given, **options)
            self.patches.enter_context(mock.patch.object(os, name, call))
        self.patches.enter_context(mock.patch.object(self.machine, "step", self.step))
        return self

    def __exit__(self, kind, value, trace) -> bool:
        self.patches.close()
        return kind is Crash


def worth_trying(points: list[str], start: int = 0) -> list[int]:
    """All of them from ``start`` on, except in a row of changes of one kind. Of the files of a folder that is
    copied or deleted only the first, a middle and the last one count, and of the files in /etc every fourth."""
    def kind(number: int) -> str:
        verb, _, path = points[number].partition(" ")
        for folder in ("/opt/cybertron.prev.tmp/", "/opt/cybertron.new.77/", "/" + STATE + "backup/", "/" + STATE + "staging/"):
            if path.startswith(folder):
                return folder
        if path.startswith("/etc/"):
            return verb + " /etc/"
        return "inside" if path == "inside" else "%s %s %d" % (verb, path, number)

    chosen = []
    for name, group in itertools.groupby(range(start, len(points)), kind):
        numbers = list(group)
        between = numbers[::4] if name.endswith(" /etc/") else [numbers[len(numbers) // 2]]
        chosen += sorted({numbers[0], *between, numbers[-1]})
    return chosen


@needs_ssh_keygen
class RecoveryCase(unittest.TestCase):
    def setUp(self):
        # Waiting for the disk takes most of the time, and nothing here could notice whether it happened.
        patch = mock.patch.object(os, "fsync", lambda descriptor: None)
        patch.start()
        self.addCleanup(patch.stop)

    def machine(self, **attributes):
        machine = GRID.machine(**{"real_self_check": False, **attributes})
        self.addCleanup(shutil.rmtree, machine.root, True)
        return machine

    def messages(self, machine):
        return [row[0] for row in rows(machine.root / DATA / "grid.db", "SELECT content FROM messages ORDER BY id")]

    def write(self, machine, statement):
        with contextlib.closing(sqlite3.connect(machine.root / DATA / "grid.db")) as connection, connection:
            connection.execute(statement)

    def stop_at(self, machine, state, when="after"):
        """End the upgrade when it enters this state (the marker and the status say so already)."""
        enter = machine.module.Updater.enter

        def entering(updater, name):
            enter(updater, name)
            if name == state:
                raise Crash(state)
        machine.request()
        with mock.patch.object(machine.module.Updater, "enter", entering), contextlib.suppress(Crash):
            machine.updater().upgrade()
        self.assertEqual(machine.marker()["state"], state)

    def stop_in_provision(self, machine):
        """After the code was replaced."""
        original = machine.provision

        def provision(*given):
            original(*given)
            raise Crash("provision.sh")
        machine.provision = provision
        machine.request()
        with contextlib.suppress(Crash):
            machine.updater().upgrade()
        machine.provision = original
        self.assertEqual((machine.marker()["state"], machine.version()), ("installing", NEW))

    def stop_in_rollback(self, machine):
        """At its beginning: nothing was put back."""
        with mock.patch.object(machine.module.Updater, "go_back", side_effect=Crash("go_back")):
            machine.broken = {NEW}
            machine.request()
            with contextlib.suppress(Crash):
                machine.updater().upgrade()
        self.assertEqual((machine.marker()["state"], machine.version()), ("rolling_back", NEW))

    def recover(self, machine, reboot):
        machine.boot() if reboot else machine.updater().recover()

    def assert_over(self, machine, before, state=None):
        """A final state, one version as a whole, and its data. ``before``: a picture from before the upgrade."""
        self.assertIsNone(machine.marker())
        found = machine.status()
        self.assertIn(found["state"], FINAL, found)
        if state:
            self.assertEqual(found["state"], state, found)
        self.assertNotIn("database", found)
        self.assertEqual(machine.units["cybertron.service"], "active")
        self.assertEqual(machine.units["cybertron-firewall.service"], "active")
        self.assertEqual([start for start in machine.server_starts if start[2]], [], "the server has made an empty database")
        self.assertEqual([start for start in machine.server_starts if start[0] == OLD and start[1]], [],
                         "the old server was started on the data of the new one")
        after = picture(machine.root, *SYSTEM)
        if found["state"] == "done":
            self.assertEqual(machine.version(), NEW)
            self.assertEqual(self.messages(machine)[:2], [BEFORE, AFTER])
            self.assertIn(b"CYBERTRON_NEW_SETTING", after["etc/cybertron/cybertron.env"][1])
            trust = after["usr/local/lib/cybertron-update/current"][1]
            self.assertIn("usr/local/lib/cybertron-update/%s/release-signers" % trust, after)
            self.assertEqual(after["opt/cybertron.prev/VERSION.json"], before["opt/cybertron/VERSION.json"])
        else:
            self.assertEqual(self.messages(machine), [BEFORE])
            new = {name for name in after if name not in before and after[name][1] is None}     # empty folders
            self.assertEqual({name: value for name, value in after.items() if name not in new}, before)
        self.assertEqual(rows(machine.root / DATA / "grid.db", "PRAGMA quick_check"), [("ok",)])
        self.assertEqual(set(os.listdir(machine.root / STATE)) - {"status.json", "seen.json", "update.log", ".lock",
                                                                  ".cybertron-update.tmp"}, set())
        self.assertEqual(set(os.listdir(machine.root / "opt")) - {"cybertron", "cybertron.prev"}, set())

    def assert_recovers(self, machine, before, reboot, state=None):
        self.recover(machine, reboot)
        self.assert_over(machine, before, state)
        # once more, and nothing happens any more: what was written since then stays
        self.write(machine, "INSERT INTO messages(program_id, content) VALUES(1, 'later')")
        status, whole = machine.status(), picture(machine.root, *SYSTEM)
        self.recover(machine, True)
        self.assertEqual(self.messages(machine)[-1 if status["state"] != "done" else -2], "later")
        self.assertEqual((machine.status(), picture(machine.root, *SYSTEM)), (status, whole))


class EveryMomentTests(RecoveryCase):
    """The exhaustive ones: first count the changes of a whole run, then end it before each of them."""

    def changes(self, **attributes):
        machine = self.machine(**attributes)
        machine.request()
        with Power(machine) as power:
            machine.updater().upgrade()
        return power.points

    def every_moment(self, reboot, **attributes):
        """With attributes, only the moments from which on the run differs from that of a good upgrade."""
        points, same = self.changes(**attributes), 0
        if attributes:
            same = len(os.path.commonprefix([points, self.changes()])) - 1
            self.assertGreater(same, 50)
        before = picture(GRID.template, *SYSTEM)
        chosen = worth_trying(points, same)
        self.assertGreater(len(chosen), 20)
        for point in chosen:
            machine = self.machine(**attributes)
            machine.request()
            with Power(machine, point) as power:
                machine.updater().upgrade()
            self.assertTrue(power.off)
            with self.subTest(point=point, change=power.points[-1]):
                if machine.marker() is None and not (machine.root / STATE / "status.json").exists():
                    self.assertEqual(picture(machine.root, *SYSTEM), before)        # it had not even begun
                    continue
                self.assert_recovers(machine, before, reboot)
            shutil.rmtree(machine.root)

    def test_a_power_loss_during_an_upgrade(self):
        self.every_moment(True)

    def test_a_crash_during_an_upgrade(self):
        self.every_moment(False)

    def test_a_power_loss_during_an_upgrade_with_a_rollback(self):
        self.every_moment(True, broken={NEW})

    def test_a_crash_during_an_upgrade_with_a_rollback(self):
        self.every_moment(False, broken={NEW})

    def test_an_upgrade_that_fails_before_the_code_is_replaced(self):
        self.every_moment(True, provision_error={NEW: "before"})

    def test_a_second_power_loss_during_the_recovery(self):
        """And during the start that comes after it, until one goes through."""
        def interrupted(**attributes):
            machine = self.machine(**attributes)
            self.stop_in_provision(machine)
            return machine

        machine = interrupted()
        with Power(machine) as power:
            machine.boot()
        for point in worth_trying(power.points):
            machine = interrupted()
            before = picture(GRID.template, *SYSTEM)
            with Power(machine, point) as power:
                machine.boot()
            with self.subTest(point=point, change=power.points[-1]):
                with Power(machine, 7):
                    machine.boot()
                self.assert_recovers(machine, before, True, "rolled_back")
            shutil.rmtree(machine.root)


class TableTests(RecoveryCase):
    """The recovery table, row by row, with and without a restart of the machine."""

    def each(self, **attributes):
        for reboot in (True, False):
            with self.subTest(reboot=reboot):
                machine = self.machine(**attributes)
                yield machine, picture(machine.root, *SYSTEM), reboot

    def test_before_anything_was_changed(self):
        for state in ("preflight", "downloading", "verifying", "backing_up"):
            for machine, before, reboot in self.each():
                self.stop_at(machine, state)
                self.assert_recovers(machine, before, reboot, "failed")
                self.assertEqual(machine.provision_runs, [])
                self.assertEqual(machine.status()["message"], "The upgrade was interrupted. Nothing was changed.")

    def test_installing_with_the_old_code_still_in_place(self):
        for machine, before, reboot in self.each():
            self.stop_at(machine, "installing")
            put(machine.root / "etc/cybertron/cybertron.env", "half written")
            (machine.root / "opt/cybertron.new.77").mkdir()
            self.write(machine, "UPDATE settings SET value='0' WHERE key='kill'")
            self.assert_recovers(machine, before, reboot, "failed")
            self.assertNotIn("database restore", machine.log)
            self.assertIn("dpkg --force-confdef --force-confold --configure -a", machine.log)
            self.assertEqual(machine.provision_runs, [])        # the server works

    def test_installing_checking_and_rolling_back_with_the_new_code(self):
        for stop in (self.stop_in_provision, lambda machine: self.stop_at(machine, "checking"), self.stop_in_rollback):
            for machine, before, reboot in self.each():
                stop(machine)
                starts = len(machine.server_starts)
                self.assert_recovers(machine, before, reboot, "rolled_back")
                self.assertEqual({start[0] for start in machine.server_starts[starts:]}, {OLD})
                self.assertIn("Changes made after that were lost", machine.status()["message"])

    def test_the_reason_survives(self):
        for machine, before, reboot in self.each():
            self.stop_in_rollback(machine)
            self.recover(machine, reboot)
            self.assertIn("did not answer within 90 seconds", machine.status()["message"])

    def test_the_rule_against_ssh_logins_of_programs(self):
        """The VM test of January 2027: killed in ``checking``, and the machine restarted while the recovery was at work.
        Nobody had logged in since then, so /run/sshd was not there, "sshd -t" failed, and the old provision.sh deleted
        its own rule. Every other test with a restart compares that file as well."""
        def incident():
            machine = self.machine(broken={NEW})
            self.stop_at(machine, "checking")
            with mock.patch.object(machine.module.Updater, "start_old", side_effect=Crash("restart")), \
                    contextlib.suppress(Crash):
                machine.updater().recover()
            self.assertEqual((machine.marker()["state"], machine.version()), ("rolling_back", OLD))
            return machine

        machine = incident()
        before = picture(GRID.template, *SYSTEM)
        rule = before[SSH_RULE]
        self.assert_recovers(machine, before, True, "rolled_back")
        self.assertEqual(picture(machine.root, SSH_RULE)[SSH_RULE], rule)
        self.assertEqual([text for text in machine.status()["warnings"] if "ssh" in text], [])
        self.assertEqual(machine.units["ssh.service"], "inactive")      # and nothing had to start it for that

        # without what the updater does about it, this machine loses the rule as the real one did
        machine = incident()
        with mock.patch.object(machine.module.Updater, "prepare_sshd"), mock.patch.object(machine.module.Updater, "secure"):
            self.recover(machine, True)
        self.assertEqual(machine.status()["state"], "rolled_back")
        self.assertTrue([text for text in machine.status()["warnings"] if "sshd rejects its configuration" in text])
        self.assertFalse((machine.root / SSH_RULE).exists())

    def test_committing(self):
        """The new version had passed its check. It is never rolled back."""
        for machine, before, reboot in self.each():
            self.stop_at(machine, "committing")
            self.assert_recovers(machine, before, reboot, "done")
            self.assertEqual(os.readlink(machine.root / "usr/local/lib/cybertron-update/current"), NEW)
            self.assertEqual(len(machine.provision_runs), 1)

    def test_desktops_whose_unit_file_was_lost(self):
        """provision.sh writes it again, and a power loss can leave it empty. systemd does not start them then, and the
        boot unit puts the file back too late for that."""
        machine = self.machine()
        before = picture(machine.root, *SYSTEM)
        self.stop_in_provision(machine)
        put(machine.root / "etc/systemd/system/cybertron-desktop@.service", "")
        self.recover(machine, True)
        self.assert_over(machine, before, "rolled_back")
        self.assertEqual(machine.units["cybertron-desktop@scout.service"], "active")
        self.assertEqual(machine.units["cybertron-programd@scout.service"], "active")
        start = machine.log.index("systemctl start --no-block cybertron-desktop@scout.service")
        self.assertEqual(machine.log[start - 1], "systemctl reset-failed cybertron-desktop@scout.service")     # it may have given up

    def test_an_older_copy_of_the_code(self):
        """Interrupted while the new copy takes its place. Neither of the two is ever mistaken for the other."""
        def start(at=None):
            machine = self.machine()
            put(machine.root / "opt/cybertron.prev/VERSION.json", '{"version": "0.1.0"}')
            machine.request()
            with Power(machine, at) as power:
                machine.updater().upgrade()
            return machine, power.points

        points = start()[1]
        last = points.index("rename /opt/cybertron.prev")
        chosen = range(last - 3, last + 2)
        self.assertEqual(points[last - 2:last], ["unlink inside", "rmdir /opt/cybertron.prev"])     # the older one goes
        for point in chosen:
            with self.subTest(points[point]):
                machine, _ = start(point)
                machine.boot()
                self.assertEqual((machine.status()["state"], machine.version()), ("failed", OLD))
                self.assertEqual(self.messages(machine), [BEFORE])
                kept = machine.root / "opt/cybertron.prev/VERSION.json"
                self.assertTrue(not kept.exists() or "0.1.0" in kept.read_text())
                machine.request()
                self.assertEqual(machine.upgrade()["state"], "done")
                self.assertIn(OLD, kept.read_text())

    def test_what_the_boot_unit_does(self):
        """Everything is back before the firewall, the server and the desktops start, and it starts nothing."""
        machine = self.machine()
        before = picture(machine.root, *SYSTEM)
        self.stop_in_provision(machine)
        log = len(machine.log)
        self.assertEqual(machine.updater().recover_boot(), 0)
        self.assertEqual(machine.version(), OLD)
        self.assertEqual(self.messages(machine), [BEFORE])
        after = picture(machine.root, *SYSTEM)
        self.assertEqual({name: after.get(name) for name in before}, before)
        self.assertEqual((machine.marker()["state"], machine.status()["state"]), ("rolling_back", "recovering"))
        done = machine.log[log:]
        self.assertEqual([text for text in done if text.startswith("systemctl") and text != "systemctl daemon-reload"], [])
        self.assertEqual(len(machine.provision_runs), 1)
        # twice: nothing more to do
        again = len(machine.log)
        machine.updater().recover_boot()
        self.assertEqual([text for text in machine.log[again:] if "restore" in text or "systemctl" in text], [])

    def test_the_boot_unit_leaves_the_last_step_to_the_other_one(self):
        machine = self.machine()
        self.stop_at(machine, "committing")
        whole = picture(machine.root, *SYSTEM, "var")
        machine.updater().recover_boot()
        after = picture(machine.root, *SYSTEM, "var")
        after[STATE + "update.log"] = whole[STATE + "update.log"]
        self.assertEqual(after, whole)

    def test_a_boot_unit_that_fails(self):
        """The server must not make an empty database then. The other unit does the rest."""
        machine = self.machine()
        before = picture(machine.root, *SYSTEM)
        self.stop_in_provision(machine)
        database, work = machine.database, machine.root / DATA

        def fails(arguments, beat):
            if arguments[0] == "restore":
                os.rename(work / "grid.db", work / "update/elsewhere")      # the disk has gone away
            if arguments[0] in ("restore", "put-back"):
                raise machine.module.Stop("OSError: Input/output error")
            return database(arguments, beat)

        machine.database = fails
        with self.assertRaises(machine.module.DatabaseLost):
            machine.updater().recover_boot()
        self.assertEqual(machine.status()["database"], "restoring")
        self.assertEqual(machine.start_server(), "activating")
        os.rename(work / "update/elsewhere", work / "grid.db")
        machine.database = database
        self.assert_recovers(machine, before, True, "rolled_back")

    def test_a_boot_unit_that_ends_between_the_code_and_the_database(self):
        """The old server must not start on the data of the new version then."""
        machine = self.machine()
        before = picture(machine.root, *SYSTEM)
        self.stop_in_provision(machine)
        with mock.patch.object(machine.module.Updater, "put_back_database", side_effect=RuntimeError("anything")):
            with self.assertRaises(RuntimeError):
                machine.updater().recover_boot()
        self.assertEqual((machine.version(), machine.status()["database"]), (OLD, "restoring"))
        self.assertEqual(machine.start_server(), "activating")
        self.assert_recovers(machine, before, True, "rolled_back")

    def test_a_boot_unit_that_cannot_write_the_status(self):
        """Then the code stays as it is as well. The new version on its own data does no harm."""
        machine = self.machine()
        before = picture(machine.root, *SYSTEM)
        self.stop_in_provision(machine)
        show = machine.module.Updater.show

        def fails(updater, state=None, **changes):
            if changes.get("database"):
                raise OSError(28, "No space left on device")
            show(updater, state, **changes)
        with mock.patch.object(machine.module.Updater, "show", fails), self.assertRaises(OSError):
            machine.updater().recover_boot()
        self.assertEqual((machine.version(), machine.start_server()), (NEW, "active"))
        self.assert_recovers(machine, before, True, "rolled_back")

    def test_the_old_code_has_disappeared(self):
        machine = self.machine()
        self.stop_in_provision(machine)
        shutil.rmtree(machine.root / "opt/cybertron.prev")
        machine.boot()
        self.assertEqual((machine.status()["state"], machine.version()), ("rollback_failed", NEW))
        self.assertIsNone(machine.marker())
        self.assertEqual(machine.units["cybertron.service"], "active")
        self.assertEqual(self.messages(machine)[:2], [BEFORE, AFTER])
        self.assertEqual([start for start in machine.server_starts if start[2] or start[0] == OLD], [])
        self.assertIn("The version that is there now (0.3.0) was started. Install Cybertron", machine.status()["message"])

    def test_the_old_code_has_disappeared_and_the_other_one_has_an_unusual_number(self):
        """One that no release has, like a test version that somebody installed by hand. It is started all the same."""
        machine = self.machine()
        self.stop_in_provision(machine)
        put(machine.root / "opt/cybertron/VERSION.json", '{"version": "0.4.0-rc1"}')
        shutil.rmtree(machine.root / "opt/cybertron.prev")
        machine.boot()
        self.assertEqual((machine.status()["state"], machine.units["cybertron.service"]), ("rollback_failed", "active"))
        self.assertIn("The version that is there now (unknown) was started.", machine.status()["message"])

    def test_no_code_at_all(self):
        """An installation by hand was cut off between moving the one away and the other into its place."""
        machine = self.machine()
        self.stop_in_provision(machine)
        for name in ("cybertron", "cybertron.prev"):
            shutil.rmtree(machine.root / "opt" / name)
        starts = len(machine.server_starts)
        machine.boot()
        self.assertEqual((machine.status()["state"], machine.marker()), ("rollback_failed", None))
        self.assertIn("There is no version in /opt/cybertron now.", machine.status()["message"])
        self.assertEqual((len(machine.server_starts), self.messages(machine)), (starts, [BEFORE, AFTER]))

    def test_the_old_code_is_found_after_all(self):
        """A disk error looked as if it could not be put back, so the newer version was started, and that was
        interrupted. What was written since then must not be lost in the next try."""
        machine = self.machine()
        self.stop_in_provision(machine)
        rename = os.rename

        def fails(source, target):
            if str(source) == str(machine.root / "opt/cybertron"):
                raise OSError(5, "Input/output error")
            rename(source, target)
        with mock.patch.object(os, "rename", fails), contextlib.suppress(Crash), \
                mock.patch.object(machine.module.Updater, "finish", side_effect=Crash("power")):
            machine.updater().recover()
        self.assertEqual((machine.version(), machine.units["cybertron.service"]), (NEW, "active"))
        self.assertEqual(machine.marker()["database"], "kept")
        self.write(machine, "INSERT INTO messages(program_id, content) VALUES(1, 'since then')")
        machine.boot()
        self.assertEqual((machine.version(), machine.status()["state"]), (OLD, "rolled_back"))
        self.assertIn("since then", self.messages(machine))
        self.assertIn("with the data of the newer version", machine.status()["message"])

    def test_an_error_while_the_code_is_put_back(self):
        """With one half done, or all of it, the old server would run on the newer database, or there is none at all. So
        nothing is started, nothing is called final, and the next try goes on."""
        for name, number in (("rename", 2), ("fsync", 1)):
            with self.subTest(name):
                machine = self.machine()
                before = picture(machine.root, *SYSTEM)
                self.stop_in_provision(machine)
                calls, original = [], os.rename if name == "rename" else machine.module.sync_folder

                def fails(*given):
                    if str(given[-1]).startswith(str(machine.root / "opt")):
                        calls.append(given)
                        if len(calls) == number:
                            raise OSError(5, "Input/output error")
                    return original(*given)
                broken = mock.patch.object(os, "rename", fails) if name == "rename" else mock.patch.object(
                    machine.module, "sync_folder", fails)
                starts = len(machine.server_starts)
                with broken, self.assertRaises(OSError):
                    machine.updater().recover()
                self.assertEqual((machine.marker()["state"], machine.status()["database"]), ("rolling_back", "restoring"))
                self.assertEqual(len(machine.server_starts), starts)
                self.assertEqual((machine.root / "opt/cybertron").exists(), name == "fsync")
                self.assertIn("could not be put back completely", machine.status()["message"])
                self.assert_recovers(machine, before, False, "rolled_back")

    def test_a_new_upgrade_waits_for_the_recovery(self):
        machine = self.machine()
        self.stop_in_provision(machine)
        marker, runs = machine.marker(), len(machine.provision_runs)
        machine.request()
        self.assertEqual(machine.updater().upgrade(), 1)
        self.assertEqual((machine.marker(), len(machine.provision_runs)), (marker, runs))


class FinalStateTests(RecoveryCase):
    def final_crash(self, machine):
        """The final state is in the status, and the marker is still there."""
        remove = machine.module.remove

        def crash(path):
            if path.name == "in-progress.json":
                raise Crash("before the marker is removed")
            remove(path)
        machine.request()
        with mock.patch.object(machine.module, "remove", crash), contextlib.suppress(Crash):
            machine.updater().upgrade()
        self.assertIsNotNone(machine.marker())

    def test_between_the_final_state_and_the_end_of_the_marker(self):
        for attributes, state in (({}, "done"), ({"broken": {NEW}}, "rolled_back"), ({"provision_error": {NEW: "before"}}, "failed")):
            for reboot in (True, False):
                with self.subTest(state=state, reboot=reboot):
                    machine = self.machine(**attributes)
                    self.final_crash(machine)
                    self.assertEqual(machine.status()["state"], state)
                    self.write(machine, "INSERT INTO messages(program_id, content) VALUES(1, 'after the end')")
                    self.recover(machine, reboot)
                    self.assertEqual((machine.status()["state"], machine.marker()), (state, None))
                    self.assertIn("after the end", self.messages(machine))      # the snapshot is not restored again
                    self.assertEqual(machine.version(), NEW if state == "done" else OLD)

    def test_a_failed_rollback_is_final_too(self):
        machine = self.machine(broken={NEW, OLD})
        machine.upgrade()
        self.assertEqual(machine.status()["state"], "rollback_failed")
        self.write(machine, "INSERT INTO messages(program_id, content) VALUES(1, 'repaired by hand')")
        status = machine.status()
        machine.boot()
        self.assertEqual(self.messages(machine), [BEFORE, "repaired by hand"])
        self.assertEqual(machine.status(), status)

    def test_a_state_without_a_marker(self):
        """Nothing is left to do, and the next upgrade works."""
        machine = self.machine()
        put(machine.root / STATE / "status.json", json.dumps({"schema": 1, "state": "installing", "tag": TAG}))
        before = picture(machine.root, *SYSTEM)
        self.assertEqual((machine.updater().recover_boot(), machine.updater().recover()), (0, 0))
        self.assertEqual(picture(machine.root, *SYSTEM), before)
        self.assertEqual(machine.upgrade()["state"], "done")

    def test_a_damaged_marker(self):
        for text in ("", "{", "[]", '{"state": "somewhere"}', "[" * 100000, '{"state": "installing"'):
            with self.subTest(text[:20]):
                machine = self.machine()
                before = picture(machine.root, *SYSTEM)
                put(machine.root / STATE / "in-progress.json", text, 0o600)
                machine.boot()
                self.assertEqual(machine.status()["state"], "rollback_failed")
                self.assertIn("its record is damaged", machine.status()["message"])
                self.assertEqual(picture(machine.root, *SYSTEM), before)
                self.assertEqual((machine.root / STATE / "in-progress.damaged").read_text(), text)
                self.assertEqual(machine.upgrade()["state"], "done")

    def test_a_damaged_marker_during_the_restore(self):
        """The server waits for its database until somebody installs Cybertron by hand."""
        machine = self.machine()
        self.stop_in_provision(machine)
        work = machine.root / DATA
        (work / "update/replaced").mkdir()
        for name in ("grid.db-wal", "grid.db-shm", "grid.db"):
            if (work / name).exists():
                os.rename(work / name, work / "update/replaced" / name)
        status = {**machine.status(), "database": "restoring"}
        put(machine.root / STATE / "status.json", json.dumps(status))
        put(machine.root / STATE / "in-progress.json", "{", 0o600)
        machine.boot()
        self.assertEqual(machine.units["cybertron.service"], "activating")
        self.assertFalse((work / "grid.db").exists())
        # A new upgrade would take an empty database for the one of this grid, and delete what was moved away.
        machine.request()
        self.assertEqual(machine.updater().upgrade(), 1)
        self.assertEqual(machine.status()["database"], "restoring")
        self.assertEqual(rows(work / "update/replaced/grid.db", "SELECT content FROM messages"), [(BEFORE,), (AFTER,)])
        self.assertFalse((machine.root / STATE / "request.json").exists())
        self.assertEqual(machine.updater().manual_begin(), 0)
        self.assertEqual(self.messages(machine), [BEFORE, AFTER])
        self.assertEqual(machine.start_server(), "activating")      # until the installation by hand has finished
        self.assertEqual(machine.updater().manual_end(), 0)
        self.assertNotIn("database", machine.status())
        self.assertEqual(machine.start_server(), "active")

    def test_a_damaged_marker_between_the_code_and_the_database(self):
        """The old code is back and the database is not: the old server must not start on it, not even for the time that
        the installation by hand takes."""
        machine = self.machine()
        self.stop_in_provision(machine)
        with mock.patch.object(machine.module.Updater, "put_back_database", side_effect=Crash("power")), contextlib.suppress(Crash):
            machine.updater().recover_boot()
        put(machine.root / STATE / "in-progress.json", "{", 0o600)
        machine.boot()
        self.assertEqual((machine.version(), machine.units["cybertron.service"]), (OLD, "activating"))
        with contextlib.redirect_stderr(io.StringIO()) as problems:
            machine.updater().manual_begin()
        self.assertIn("The server stays off until this installation has finished", problems.getvalue())
        self.assertEqual(machine.start_server(), "activating")
        machine.before_restart = lambda: self.assertEqual(machine.updater().manual_end(), 0)
        machine.provision(GRID.tree, [], 60, lambda line: None)
        self.assertEqual((machine.version(), machine.units["cybertron.service"]), (NEW, "active"))
        self.assertEqual(self.messages(machine)[:2], [BEFORE, AFTER])
        self.assertEqual([start for start in machine.server_starts if start[0] == OLD], [])
        self.assertEqual(machine.status()["state"], "failed")
        self.assertIn("so the database was left as it was found", machine.status()["message"])


class ByHandTests(RecoveryCase):
    """provision.sh, run by hand while the marker of an interrupted upgrade is there."""

    def by_hand(self, machine, version=NEW):
        self.assertEqual(machine.updater().manual_begin(), 0)
        machine.before_restart = lambda: self.assertEqual(machine.updater().manual_end(), 0)
        machine.provision(GRID.tree if version == NEW else machine.root / "opt/cybertron", [], 60, lambda line: None)
        machine.before_restart = lambda: None

    def test_every_state(self):
        for state in ("preflight", "downloading", "verifying", "backing_up", "installing", "checking", "committing"):
            with self.subTest(state):
                machine = self.machine()
                self.stop_at(machine, state)
                self.by_hand(machine)
                self.assertIsNone(machine.marker())
                self.assertEqual(machine.status()["state"], "failed")
                self.assertIn("then installed by hand", machine.status()["message"])
                self.assertEqual(machine.version(), NEW)
                messages = self.messages(machine)
                machine.boot()                  # which must not roll back what was installed by hand
                self.assertEqual((machine.version(), self.messages(machine)[:len(messages)]), (NEW, messages))
                self.assertEqual(set(os.listdir(machine.root / STATE)) - {"status.json", "seen.json", "update.log"}, set())
                self.assertEqual(set(os.listdir(machine.root / "opt")) - {"cybertron", "cybertron.prev"}, set())

    def test_an_interrupted_rollback_before_its_database_step(self):
        """Otherwise the version that is installed now would run on a database that somebody has begun to replace."""
        machine = self.machine()
        self.stop_in_rollback(machine)
        with contextlib.redirect_stderr(io.StringIO()) as problems:
            self.assertEqual(machine.updater().manual_begin(), 0)
        self.assertIn("The server is off until this installation has finished", problems.getvalue())     # when it fails, too
        self.assertIn("Changes made after that were lost", problems.getvalue())
        self.assertEqual(self.messages(machine), [BEFORE])
        self.assertIn("systemctl stop cybertron.service", machine.log)
        self.assertEqual(machine.marker()["database"], "restored")
        self.by_hand(machine)
        self.assertEqual(self.messages(machine), [BEFORE, AFTER])
        self.assertIsNone(machine.marker())
        self.assertIn("/var/lib/cybertron/update/replaced", problems.getvalue())        # in a terminal, for whoever installs by hand
        status = machine.status()
        self.assertRegex(status["message"], r"then installed by hand\. Your data is as it was at 2027-\d\d-\d\d .* were lost\.\Z")
        self.assertEqual(status["details"], ["The newer database is kept in /var/lib/cybertron/update/replaced until the next upgrade."])

    def test_an_installation_by_hand_that_fails(self):
        """Until the next try, or the rest of the rollback, the server stays off, whoever starts it. What the new
        version writes until then would be lost, or the old one would get it."""
        for stop in (self.stop_in_provision, lambda machine: self.stop_at(machine, "checking"), self.stop_in_rollback):
            for error in ("before", "after"):
                machine = self.machine()
                before = picture(machine.root, *SYSTEM)
                stop(machine)
                with self.subTest(state=machine.marker()["state"], error=error):
                    machine.broken, machine.provision_error = set(), {NEW: error}
                    for _ in range(2):
                        with contextlib.redirect_stderr(io.StringIO()) as problems:
                            self.assertEqual(machine.updater().manual_begin(), 0)
                        self.assertIn("The server is off until this installation has finished", problems.getvalue())
                        self.assertIn("go back to version 0.2.0, with the data from before the upgrade", problems.getvalue())
                        self.assertEqual(machine.units["cybertron.service"], "inactive")
                        self.assertEqual(machine.provision(GRID.tree, [], 60, lambda line: None), 1)
                        self.assertEqual((machine.status()["database"], machine.start_server()), ("restoring", "activating"))
                    machine.boot()
                    self.assert_over(machine, before, "rolled_back")

    def test_it_fails_after_the_old_server_went_on(self):
        """The new version never ran, and the recovery did not come to its end. The copy of the database is from before
        the upgrade, and the old server has worked since."""
        for state in ("installing", "rolling_back"):
            with self.subTest(state):
                machine = self.machine()
                before = picture(machine.root, *SYSTEM)
                self.stop_at(machine, "installing")
                if state == "rolling_back":
                    with mock.patch.object(machine.module.Updater, "go_back", side_effect=Crash("go_back")), contextlib.suppress(Crash):
                        machine.updater().recover()
                self.assertEqual(machine.marker()["state"], state)
                self.write(machine, "INSERT INTO messages(program_id, content) VALUES(1, 'since then')")
                machine.provision_error = {NEW: "after"}
                for again in (False, True):
                    with contextlib.redirect_stderr(io.StringIO()) as problems:
                        self.assertEqual(machine.updater().manual_begin(), 0)
                    self.assertEqual("go back to version 0.2.0." in problems.getvalue(), again)     # with the data as it is
                    self.assertEqual(machine.provision(GRID.tree, [], 60, lambda line: None), 1)
                machine.boot()
                self.assertEqual((machine.version(), machine.status()["state"]), (OLD, "rolled_back"))
                self.assertEqual(self.messages(machine), [BEFORE, "since then"])
                self.assertIn("and your data was not changed", machine.status()["message"])
                after = picture(machine.root, *SYSTEM)
                self.assertEqual({name: after.get(name) for name in before}, before)
                self.assertNotIn("database", machine.status())

    def test_it_fails_after_everything_was_back(self):
        """Only the last steps of the rollback were missing. Then another version is there, or for a moment none, and
        that must not be called the old one."""
        for there in (True, False):
            with self.subTest(there):
                machine = self.machine(broken={NEW})
                with mock.patch.object(machine.module.Updater, "start_old", side_effect=Crash("start_old")), contextlib.suppress(Crash):
                    machine.upgrade()
                machine.start("cybertron.service")
                self.write(machine, "INSERT INTO messages(program_id, content) VALUES(1, 'since then')")
                machine.broken, machine.provision_error = set(), {NEW: "after"}
                machine.updater().manual_begin()
                self.assertEqual(machine.units["cybertron.service"], "active")      # the old server goes on
                self.assertEqual(machine.provision(GRID.tree, [], 60, lambda line: None), 1)
                machine.provision_error = {}
                if not there:
                    shutil.rmtree(machine.root / "opt/cybertron")
                runs = len(machine.provision_runs)
                machine.boot()
                status = machine.status()
                self.assertEqual((status["state"], machine.marker(), len(machine.provision_runs)), ("rollback_failed", None, runs))
                self.assertIn("After that, another version was being installed by hand", status["message"])
                self.assertIn("that is there now (0.3.0) was started" if there else "There is no version in /opt/cybertron now",
                              status["message"])
                self.assertEqual(self.messages(machine)[:2], [BEFORE, "since then"])
                self.assertEqual(machine.units["cybertron.service"], "active" if there else "activating")
                if there:
                    self.by_hand(machine)
                    self.assertEqual(machine.status()["state"], "failed")

    def test_a_folder_with_the_number_of_a_deleted_one(self):
        """File systems use them again. What was installed by hand is then not taken for the code from before the upgrade."""
        for stop in (self.stop_in_provision, self.stop_in_rollback):
            machine = self.machine()
            before = picture(machine.root, *SYSTEM)
            stop(machine)
            with self.subTest(machine.marker()["state"]):
                machine.broken, machine.provision_error = set(), {NEW: "after"}
                for _ in range(2):
                    machine.updater().manual_begin()
                    machine.provision(GRID.tree, [], 60, lambda line: None)
                    marker = machine.marker()
                    marker["inodes"]["install"] = os.stat(machine.root / "opt/cybertron").st_ino
                    put(machine.root / STATE / "in-progress.json", json.dumps(marker), 0o600)
                machine.boot()
                self.assert_over(machine, before, "rolled_back")

    def test_a_power_loss_during_an_installation_by_hand(self):
        """Until the record is closed the rollback goes on afterwards, with a database that no newer server has used.
        From then on nothing of it counts any more."""
        for closed in (False, True):
            with self.subTest(closed):
                machine = self.machine()
                self.stop_in_rollback(machine)
                machine.broken = set()
                machine.updater().manual_begin()

                def before_restart():
                    if not closed:
                        raise Crash("power")
                    machine.updater().manual_end()
                machine.before_restart = before_restart
                with contextlib.suppress(Crash):
                    machine.provision(GRID.tree, [], 60, lambda line: None)
                self.assertEqual((machine.version(), machine.marker() is None), (NEW, closed))
                machine.before_restart = lambda: None
                machine.boot()
                self.assertEqual((machine.version(), machine.status()["state"]), (NEW, "failed") if closed else (OLD, "rolled_back"))
                self.assertEqual(self.messages(machine)[:2], [BEFORE, AFTER] if closed else [BEFORE])
                self.assertEqual([start for start in machine.server_starts if start[0] == OLD and start[1]], [])

    def test_a_power_loss_while_the_record_is_closed(self):
        """Before each change that manual_end makes. Either the rollback still has everything it needs, or the
        installation by hand counts."""
        def until_then(state):
            machine = self.machine()
            self.stop_at(machine, state) if state != "rolling_back" else self.stop_in_rollback(machine)
            machine.broken = set()
            machine.updater().manual_begin()
            with mock.patch.object(machine, "start_server", lambda: "inactive"):        # it is not restarted before that
                machine.provision(GRID.tree, [], 60, lambda line: None)
            return machine

        before = picture(GRID.template, *SYSTEM)
        for state in ("installing", "checking", "rolling_back"):
            machine = until_then(state)
            with Power(machine) as power:
                machine.updater().manual_end()
            self.assertGreater(len(power.points), 5)
            seen = set()
            for point in range(len(power.points)):
                machine = until_then(state)
                with Power(machine, point):
                    machine.updater().manual_end()
                closed = machine.marker() is None
                seen.add(closed)
                with self.subTest(state=state, point=power.points[point]):
                    machine.boot()
                    if closed:
                        self.assertEqual((machine.version(), machine.status()["state"]), (NEW, "failed"))
                        self.assertEqual(self.messages(machine)[0], BEFORE)
                    else:
                        self.assert_over(machine, before, "rolled_back")
                shutil.rmtree(machine.root)
            self.assertEqual(seen, {False, True})

    def test_the_old_code_is_gone_and_the_database_was_moved_away(self):
        """By an installation by hand that was cut off. The version that is there must not begin with an empty one."""
        machine = self.machine()
        self.stop_in_rollback(machine)
        machine.broken = set()
        with mock.patch.object(machine.module, "_carry_over", side_effect=Crash("power")), contextlib.suppress(Crash):
            machine.updater().manual_begin()
        self.assertFalse((machine.root / DATA / "grid.db").exists())
        shutil.rmtree(machine.root / "opt/cybertron.prev")
        machine.boot()
        self.assertEqual((machine.version(), machine.status()["state"]), (NEW, "rollback_failed"))
        self.assertNotIn("database", machine.status())
        self.assertEqual(self.messages(machine)[:2], [BEFORE, AFTER])
        self.assertEqual([start for start in machine.server_starts if start[2]], [])
        self.assertEqual(machine.units["cybertron.service"], "active")
        self.assertNotIn("Your data is as it was", machine.status()["message"])

    def test_the_old_code_is_gone_and_the_database_was_put_back(self):
        """Also by an installation by hand that was cut off. The newer version goes on with it, and the message says so."""
        machine = self.machine()
        self.stop_in_rollback(machine)
        machine.broken = set()
        machine.updater().manual_begin()
        shutil.rmtree(machine.root / "opt/cybertron.prev")
        machine.boot()
        self.assertEqual((machine.version(), machine.status()["state"]), (NEW, "rollback_failed"))
        self.assertEqual((self.messages(machine), machine.units["cybertron.service"]), ([BEFORE, AFTER], "active"))
        self.assertIn("Your data is as it was at 2027-", machine.status()["message"])

    def test_the_old_code_is_gone_and_the_database_too(self):
        machine = self.machine()
        self.stop_in_rollback(machine)
        machine.broken = set()
        machine.updater().manual_begin()
        shutil.rmtree(machine.root / "opt/cybertron.prev")
        shutil.rmtree(machine.root / DATA / "update/replaced")
        os.rename(machine.root / DATA / "grid.db", machine.root / "elsewhere")
        machine.boot()
        self.assertEqual((machine.status()["state"], machine.status()["database"]), ("rollback_failed", "restoring"))
        self.assertIsNotNone(machine.marker())
        self.assertEqual(machine.start_server(), "activating")
        self.assertIn("first put another copy in place: delete grid.db-wal", machine.status()["message"])
        self.assertIn(" The old version is not there any more. The database could not be put back", machine.status()["message"])
        os.rename(machine.root / "elsewhere", machine.root / DATA / "grid.db")
        machine.boot()
        self.assertEqual((self.messages(machine), machine.units["cybertron.service"]), ([BEFORE, AFTER], "active"))
        self.assertIsNone(machine.marker())

    def test_an_interrupted_rollback_during_its_database_step(self):
        """At each of its changes."""
        def rollback():
            machine = self.machine()
            self.stop_in_rollback(machine)
            # a server that was killed leaves its log behind
            connection = sqlite3.connect(machine.root / DATA / "grid.db")
            self.addCleanup(connection.close)
            connection.execute("INSERT INTO messages(program_id, content) VALUES(1, 'only in the log')")
            connection.commit()
            return machine, machine.updater()

        machine, updater = rollback()
        updater.load()
        with Power(machine) as power:
            updater.restore(running=True)
        chosen = [number for number, label in enumerate(power.points) if DATA in label]
        self.assertGreater(len(chosen), 4)
        for point in chosen:
            machine, updater = rollback()
            updater.load()
            with Power(machine, point) as power:
                updater.restore(running=True)
            with self.subTest(power.points[-1]):
                self.by_hand(machine)
                self.assertEqual(self.messages(machine), [BEFORE, AFTER])
                self.assertNotIn("database", machine.status())
                self.assertEqual([start for start in machine.server_starts if start[2]], [])

    def test_a_rollback_that_had_put_the_database_back_already(self):
        machine = self.machine(broken={NEW})
        with mock.patch.object(machine.module.Updater, "start_old", side_effect=Crash("start_old")), contextlib.suppress(Crash):
            machine.upgrade()
        machine.start("cybertron.service")
        self.write(machine, "INSERT INTO messages(program_id, content) VALUES(1, 'since then')")
        machine.updater().manual_begin()
        self.assertEqual(self.messages(machine), [BEFORE, "since then"])

    def test_a_database_that_is_lost(self):
        """provision.sh must not go on then: it would start the server. Another copy that somebody puts there is used."""
        machine = self.machine()
        self.stop_in_rollback(machine)
        machine.broken = set()
        for name in ("grid.db", "update/snapshot.db"):
            os.unlink(machine.root / DATA / name)
        put(machine.root / DATA / "update/replaced/grid.db-wal", "of a database that is gone")
        with self.assertRaises(machine.module.DatabaseLost):
            machine.updater().manual_begin()
        self.assertFalse((machine.root / DATA / "grid.db-wal").exists())        # it would be taken for that of the next one
        self.assertEqual((machine.status()["database"], machine.start_server()), ("restoring", "activating"))
        shutil.copy(GRID.template / DATA / "grid.db", machine.root / DATA / "grid.db")
        self.by_hand(machine)
        self.assertEqual((self.messages(machine), machine.status()["state"]), ([BEFORE, AFTER], "failed"))
        self.assertEqual(machine.units["cybertron.service"], "active")

    def test_a_repair_after_a_failed_rollback(self):
        """The status asks for it, and must not go on doing so."""
        for damaged in (False, True):
            with self.subTest(damaged):
                machine = self.machine(broken={NEW, OLD})
                if damaged:
                    put(machine.root / STATE / "in-progress.json", "{", 0o600)
                    machine.updater().recover()
                else:
                    machine.upgrade()
                self.assertEqual((machine.status()["state"], machine.marker()), ("rollback_failed", None))
                machine.broken = set()
                self.by_hand(machine)
                self.assertEqual(machine.status()["state"], "failed")
                self.assertIn("so did going back, and Cybertron was then installed by hand", machine.status()["message"])
                self.assertEqual(machine.version(), NEW)

    def test_without_an_interrupted_upgrade(self):
        machine = self.machine()
        for status in (None, {"schema": 1, "state": "done", "message": "x"}):
            if status:
                put(machine.root / STATE / "status.json", json.dumps(status))
            whole = picture(machine.root, *SYSTEM, "var")
            machine.updater().manual_begin()
            machine.updater().manual_end()
            self.assertEqual(picture(machine.root, *SYSTEM, "var"), whole)
        put(machine.root / STATE / "status.json", json.dumps({"schema": 1, "state": "installing"}))
        machine.updater().manual_begin()
        machine.updater().manual_end()
        self.assertEqual(machine.status()["state"], "failed")


if __name__ == "__main__":
    unittest.main()
