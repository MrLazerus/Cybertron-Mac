"""Snapshots of a program's home: vm/cybertron-snapshot through gridctl (SPEC section 13.3). Runs without root, in a temporary folder."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_vm_gridctl import GRIDCTL, GridctlCase


def load():
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader = importlib.machinery.SourceFileLoader("cybertron_snapshot", str(Path(GRIDCTL).parent / "cybertron-snapshot"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("cybertron_snapshot", loader))
        loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = before


snap = load()


def look(home: Path) -> dict:
    """Everything in a folder: kind, mode, and contents."""
    out = {}
    for folder, dirs, files in os.walk(home):
        for name in dirs + files:
            path = Path(folder, name)
            st = path.lstat()
            key = str(path.relative_to(home))
            if stat.S_ISLNK(st.st_mode):
                out[key] = ("link", os.readlink(path))
            elif stat.S_ISDIR(st.st_mode):
                out[key] = ("dir", stat.S_IMODE(st.st_mode))
            elif stat.S_ISREG(st.st_mode):
                out[key] = ("file", stat.S_IMODE(st.st_mode), path.read_bytes() if os.access(path, os.R_OK) else None)
            else:
                out[key] = ("other",)
    return out


class SnapshotCase(GridctlCase):
    def setUp(self):
        super().setUp()
        self.ok("program-create", "scout", "10")
        self.home = self.root / "home/program-scout"
        self.home.mkdir(parents=True, exist_ok=True)
        self.store = self.root / "var/lib/cybertron-snapshots/scout"
        self.addCleanup(self.open_up)
        self.put("Projects/one.txt", "one")
        self.put("Projects/deep/two.sh", "echo two", 0o755)
        (self.home / "Empty").mkdir()
        (self.home / "link").symlink_to("Projects/one.txt")

    def open_up(self):
        for folder, _, _ in os.walk(self.root):
            os.chmod(folder, 0o700)

    def put(self, name, data, mode=0o644):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        path.chmod(mode)
        return path

    def create(self, kind="manual", mb=100, **head):
        return self.ok("snapshot-create", "scout", kind, str(mb), stdin=json.dumps(head))

    def restore(self, number, mb=100):
        return self.ok("snapshot-restore", "scout", number, str(mb))

    def listed(self):
        return self.ok("snapshot-list", "scout")["snapshots"]

    def objects(self):
        return sorted(p for p in (self.store / "objects").rglob("*") if p.is_file())


class RoundTripTests(SnapshotCase):
    def test_everything_goes_back_and_the_going_back_can_be_undone(self):
        before = look(self.home)
        number = self.create(why="test", run_id=7)["id"]
        self.put("Projects/one.txt", "changed")
        shutil.rmtree(self.home / "Projects/deep")
        (self.home / "Empty").rmdir()
        (self.home / "link").unlink()
        (self.home / "link").symlink_to("elsewhere")
        self.put("New/thing.txt", "new")
        after = look(self.home)
        diff = self.ok("snapshot-compare", "scout", number)
        self.assertEqual((diff["back_files"], diff["changed_files"], diff["gone_files"]),
                         (["Projects/deep/two.sh"], ["Projects/one.txt", "link"], ["New/thing.txt"]))
        self.assertEqual(look(self.home), after, "comparing changes nothing")
        done = self.restore(number)
        self.assertEqual(done["failed"], 0)
        self.assertEqual(look(self.home), before)
        heads = self.listed()
        self.assertEqual([h["kind"] for h in heads], ["safety", "manual"])
        self.assertEqual((heads[1]["why"], heads[1]["run_id"], heads[1]["files"]), ("test", 7, 2))
        self.restore(done["safety"])
        self.assertEqual(look(self.home), after)

    def test_time_of_a_file_comes_back(self):
        path = self.put("old.txt", "x")
        os.utime(path, ns=(10**18, 10**18))
        number = self.create()["id"]
        path.write_text("y")
        self.restore(number)
        self.assertEqual(path.stat().st_mtime_ns, 10**18)

    def test_a_file_and_a_folder_that_changed_places(self):
        self.put("a", "file")
        self.put("b/inner", "in a folder")
        before = look(self.home)
        number = self.create()["id"]
        (self.home / "a").unlink()
        self.put("a/x", "x")
        shutil.rmtree(self.home / "b")
        self.put("b", "now a file")
        self.assertEqual(self.restore(number)["failed"], 0)
        self.assertEqual(look(self.home), before)

    def test_read_only_folders(self):
        self.put("mod/pkg/a.go", "package a", 0o444)
        (self.home / "mod/pkg").chmod(0o555)
        before = look(self.home)
        number = self.create()["id"]
        (self.home / "mod/pkg").chmod(0o755)
        (self.home / "mod/pkg/a.go").unlink()
        self.put("mod/pkg/b.go", "package b")
        (self.home / "mod/pkg").chmod(0o555)
        self.assertEqual(self.restore(number)["failed"], 0)
        self.assertEqual(look(self.home), before)

    def test_large_and_empty_files(self):
        data = os.urandom(3 * snap.CHUNK + 17)
        self.put("big.bin", data)
        self.put("zeros.bin", b"\0" * (5 * snap.CHUNK))
        self.put("nothing", "")
        number = self.create()["id"]
        for name in ("big.bin", "zeros.bin", "nothing"):
            (self.home / name).unlink()
        self.restore(number)
        self.assertEqual((self.home / "big.bin").read_bytes(), data)
        self.assertEqual((self.home / "zeros.bin").read_bytes(), b"\0" * (5 * snap.CHUNK))
        self.assertEqual((self.home / "nothing").read_bytes(), b"")

    def test_odd_names(self):
        for name in ("with space", "new\nline", "-rf", "quote'\"", "umlaut \u00e4"):
            self.put(name, name)
        before = look(self.home)
        number = self.create()["id"]
        for path in list(self.home.iterdir()):
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
        self.restore(number)
        self.assertEqual(look(self.home), before)


class WhatIsLeftAloneTests(SnapshotCase):
    def test_caches_and_the_browser(self):
        self.put(".cache/x", "c")
        self.put(".cybertron/chrome-profile/Cookies", "cookie one")
        self.put(".cybertron/inbox/mail.txt", "mail")
        number = self.create()["id"]
        self.put(".cache/x", "c2")
        self.put(".cybertron/chrome-profile/Cookies", "cookie two")
        (self.home / ".cybertron/inbox/mail.txt").unlink()
        self.restore(number)
        self.assertEqual((self.home / ".cache/x").read_text(), "c2")
        self.assertEqual((self.home / ".cybertron/chrome-profile/Cookies").read_text(), "cookie two")
        self.assertEqual((self.home / ".cybertron/inbox/mail.txt").read_text(), "mail")

    def test_what_cannot_be_kept_stays(self):
        number = self.create()["id"]
        (self.home / "New").mkdir()
        os.mkfifo(self.home / "New/pipe")
        self.put("New/plain", "goes")
        self.assertEqual(self.create("auto")["left_out"], 1)
        self.restore(number)
        self.assertTrue(stat.S_ISFIFO((self.home / "New/pipe").lstat().st_mode))
        self.assertFalse((self.home / "New/plain").exists())

    def test_a_locked_file_cannot_withdraw(self):
        self.put("Projects/locked.txt", "right", 0o600)
        number = self.create()["id"]
        self.put("Projects/locked.txt", "wrong").chmod(0o000)
        self.put("New/secret", "mine").chmod(0o000)
        (self.home / "New").chmod(0o000)
        (self.home / "Projects").chmod(0o000)
        self.home.chmod(0o000)
        done = self.restore(number)
        self.assertEqual((done["failed"], (self.home / "Projects/locked.txt").read_text()), (0, "right"))
        self.assertFalse((self.home / "New").exists())
        self.restore(done["safety"])
        found = look(self.home)
        self.assertEqual((found["New"], found["Projects"]), (("dir", 0), ("dir", 0)), "also the locks come back")

    def test_what_is_in_the_way_and_could_not_be_kept_is_moved_aside(self):
        number = self.create()["id"]
        (self.home / "Projects/one.txt").unlink()
        os.mkfifo(self.home / "Projects/one.txt")
        done = self.restore(number)
        self.assertEqual((done["failed"], done["aside"]), (0, 1))
        self.assertEqual((self.home / "Projects/one.txt").read_text(), "one")
        self.assertTrue(stat.S_ISFIFO((self.home / "Projects/one.txt.before-going-back").lstat().st_mode))

    def test_holes_stay_holes(self):
        path = self.home / "disk.img"
        with open(path, "wb") as out:
            out.write(b"start")
            out.truncate(64 * 1024 * 1024)
        number = self.create()["id"]
        path.unlink()
        self.restore(number)
        self.assertEqual(path.stat().st_size, 64 * 1024 * 1024)
        self.assertEqual(path.read_bytes()[:6], b"start\0")
        if sys.platform.startswith("linux"):
            self.assertLess(path.stat().st_blocks * 512, 8 * 1024 * 1024)

    def test_a_link_is_never_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "private.txt").write_text("not for the store")
        self.put("docs/private.txt", "mine")
        number = self.create()["id"]
        shutil.rmtree(self.home / "docs")
        (self.home / "docs").symlink_to(outside)
        (self.home / "one").symlink_to(outside / "private.txt")
        made = self.create("auto")
        names = snap.Store(str(self.store.parent), "scout", str(self.home)).entries(made["id"])["entries"]
        self.assertEqual((names["docs"]["t"], names["one"]["t"]), ("l", "l"))
        self.assertNotIn("docs/private.txt", names)
        self.restore(number)
        self.assertEqual((outside / "private.txt").read_text(), "not for the store")
        self.assertEqual((self.home / "docs/private.txt").read_text(), "mine")
        self.assertFalse((self.home / "docs").is_symlink())

    def test_the_store_is_closed(self):
        self.create()
        for path in (self.store.parent, self.store, self.store / "snaps", self.store / "objects"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700, path)


class StoreTests(SnapshotCase):
    def test_contents_are_kept_once_and_go_with_the_last_snapshot(self):
        first = self.create()["id"]
        count = len(self.objects())
        self.assertTrue(self.create("auto")["unchanged"])
        self.put("Projects/copy.txt", "one")
        second = self.create()
        self.assertEqual((second["added"], len(self.objects())), (0, count))
        self.put("Projects/three.txt", "three")
        third = self.create()["id"]
        self.assertEqual(len(self.objects()), count + 1)
        self.ok("snapshot-delete", "scout", third)
        self.assertEqual(len(self.objects()), count)
        self.ok("snapshot-delete", "scout", second["id"])
        self.ok("snapshot-delete", "scout", first)
        self.assertEqual((self.objects(), self.listed()), ([], []))

    def test_a_change_that_hides_its_time_is_seen(self):
        path = self.home / "Projects/one.txt"
        before = path.stat().st_mtime_ns
        self.create()
        path.write_text("two")                          # the same size
        os.utime(path, ns=(before, before))
        number = self.create("auto")
        self.assertNotIn("unchanged", number)
        path.write_text("xyz")
        self.restore(number["id"])
        self.assertEqual(path.read_text(), "two")

    def test_the_oldest_automatic_ones_make_room(self):
        manual = self.create()["id"]
        made = []
        for _ in range(4):
            self.put("noise.bin", os.urandom(400_000))
            made.append(self.create("auto", mb=1)["id"])
        kept = [h["id"] for h in self.listed()]
        self.assertIn(manual, kept)
        self.assertIn(made[-1], kept)
        self.assertNotIn(made[0], kept)
        self.assertLessEqual(self.ok("snapshot-list", "scout")["bytes"], 1024 * 1024)

    def test_nothing_is_lost_when_there_is_no_room(self):
        self.put("noise.bin", os.urandom(800_000))
        self.create(mb=1)
        self.put("noise.bin", os.urandom(800_000))
        before = self.listed(), self.objects()
        self.assertIn("take up the space", self.fails("snapshot-create", "scout", "auto", "1", stdin="{}"))
        self.assertEqual((self.listed(), self.objects()), before)
        self.put("noise.bin", os.urandom(1_500_000))
        self.assertIn("more space", self.fails("snapshot-create", "scout", "manual", "1", stdin="{}"))
        self.assertEqual((self.listed(), self.objects()), before)

    def test_going_back_to_the_oldest_does_not_throw_it_away(self):
        self.put("noise.bin", os.urandom(700_000))
        first = self.create("auto", mb=1)["id"]
        want = (self.home / "noise.bin").read_bytes()
        self.put("noise.bin", os.urandom(700_000))
        self.restore(first, mb=1)
        self.assertEqual((self.home / "noise.bin").read_bytes(), want)
        self.assertEqual(self.listed()[0]["kind"], "safety")

    def test_a_full_disk(self):
        store = snap.Store(str(self.store.parent), "scout", str(self.home), min_free=1 << 62)
        with store, self.assertRaisesRegex(snap.SnapshotError, "almost full"):
            store.create("auto", 100, {})

    def test_too_many_files(self):
        with mock.patch.object(snap, "MAX_FILES", 3), snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0) as store:
            with self.assertRaisesRegex(snap.SnapshotError, "more than 3 files"):
                store.create("auto", 100, {})

    def test_what_is_left_out_counts_too(self):
        (self.home / "pipes").mkdir()
        for number in range(20):
            os.mkfifo(self.home / ("pipes/%d" % number))
        with mock.patch.object(snap, "MAX_FILES", 15), snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0) as store:
            with self.assertRaisesRegex(snap.SnapshotError, "more than 15 files"):
                store.create("auto", 100, {})
        with mock.patch.object(snap, "MAX_NAMES", 100), snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0) as store:
            with self.assertRaisesRegex(snap.SnapshotError, "names"):
                store.create("auto", 100, {})

    def test_it_does_not_read_for_ever(self):
        with mock.patch.dict(snap.SECONDS, {"create": -1}), snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0) as store:
            with self.assertRaisesRegex(snap.SnapshotError, "too long"):
                store.create("auto", 100, {})
        self.assertEqual(self.listed(), [])

    def test_the_order_holds_when_the_clock_goes_back(self):
        with snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0) as store:
            first = store.create("manual", 100, {})["id"]
            self.put("x", "x")
            with mock.patch.object(snap.time, "gmtime", lambda *_: (2001, 1, 1, 0, 0, 0, 0, 1, 0)):
                second = store.create("manual", 100, {})["id"]
            self.assertGreater(second, first)
            self.assertEqual(store.heads()[0]["id"], second)


class BlockedTests(SnapshotCase):
    """A program must not be able to take the way back from the user."""

    def test_the_folder_of_the_preparation_is_taken(self):
        before = look(self.home)
        number = self.create()["id"]
        self.put("Projects/one.txt", "changed")
        self.put(".cybertron-restore/a/b/c/d/x", "x", 0o400)
        for path in ("a/b/c/d", "a/b/c", "a/b", "a", ""):
            (self.home / ".cybertron-restore" / path).chmod(0o555 if path else 0o000)
        self.assertEqual(self.restore(number)["failed"], 0)
        self.assertEqual(look(self.home), before)
        self.put(".cybertron-restore", "a file")
        self.restore(number)
        self.assertEqual(look(self.home), before)

    def test_very_deep_folders(self):
        before = look(self.home)
        number = self.create()["id"]
        here = os.getcwd()
        os.chdir(self.home)
        try:
            for _ in range(600):
                os.mkdir("deeper")
                os.chdir("deeper")
        finally:
            os.chdir(here)
        self.assertEqual(self.ok("snapshot-restore", "scout", number, "100", "without")["failed"], 0)
        self.assertEqual(look(self.home), before)

    def test_without_keeping_what_is_there_now(self):
        self.put(".cache/thing", "cache")
        before = look(self.home)
        number = self.create()["id"]
        self.put("Projects/one.txt", "changed")
        self.put("Projects/more.txt", "new")
        for name in range(30):
            self.put("Flood/%d" % name, "x")
        (self.home / "Flood").chmod(0o000)
        self.put("noise.bin", os.urandom(1_500_000))
        self.assertIn("more space", self.fails("snapshot-restore", "scout", number, "1"))
        self.assertIsNone(self.ok("snapshot-list", "scout")["unfinished"], "nothing was changed yet")
        self.assertEqual((self.home / "Projects/one.txt").read_text(), "changed")
        with mock.patch.object(snap, "MAX_FILES", 15):
            with snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0) as store:
                with self.assertRaisesRegex(snap.SnapshotError, "more than"):
                    store.restore(number, 100)
                done = store.restore(number, 100, force=True)
                store.settle()
        self.assertEqual((done["failed"], done["safety"]), (0, None))
        self.assertEqual(look(self.home), before)
        self.assertEqual([h["kind"] for h in self.listed()], ["manual"])
        self.assertEqual(self.run_ctl("snapshot-restore", "scout", number, "1", "perhaps")[0], 2)

    def test_what_the_snapshot_left_out_survives_that_too(self):
        (self.home / "deep/er").mkdir(parents=True)
        os.mkfifo(self.home / "deep/er/pipe")
        number = self.create()["id"]
        self.put("deep/er/new", "x")
        self.ok("snapshot-restore", "scout", number, "100", "without")
        self.assertEqual(os.listdir(self.home / "deep/er"), ["pipe"])


class SecondReviewTests(SnapshotCase):
    def store_of(self, **more):
        return snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0, **more)

    def test_a_child_that_is_stopped_does_not_hold_everything_up(self):
        real = snap.read_home

        def stopped(*args):
            os.kill(os.getpid(), snap.signal.SIGSTOP)
            real(*args)
        began = snap.time.monotonic()
        with mock.patch.object(snap, "read_home", stopped), mock.patch.dict(snap.SECONDS, {"create": 0.5}), self.store_of() as store:
            with self.assertRaisesRegex(snap.SnapshotError, "too long"):
                store.create("auto", 100, {})
        self.assertLess(snap.time.monotonic() - began, 30)
        self.create()

    def test_a_restore_does_not_wait_for_what_the_program_holds_up(self):
        called = []
        with self.store_of():
            second = self.store_of(impatient=lambda: called.append(1))
            with mock.patch.object(snap, "LOCK_SECONDS", 4), self.assertRaises(snap.SnapshotError):
                second.__enter__()
            second._lock.close()
        self.assertEqual(called, [1])

    def test_a_folder_with_a_pipe_in_the_place_of_a_file(self):
        number = self.create()["id"]
        (self.home / "Projects/one.txt").unlink()
        (self.home / "Projects/one.txt").mkdir()
        os.mkfifo(self.home / "Projects/one.txt/pipe")
        self.put("Projects/one.txt/more", "x")
        done = self.restore(number)
        self.assertEqual((done["failed"], done["aside"], (self.home / "Projects/one.txt").read_text()), (0, 1, "one"))
        self.assertEqual(sorted(os.listdir(self.home / "Projects/one.txt.before-going-back")), ["more", "pipe"])

    def test_a_change_that_leaves_no_trace_is_seen_by_a_restore(self):
        path = self.put("Projects/one.txt", "AAA")
        with mock.patch.object(snap, "mark", lambda st: [1, 2, 3, 4]), mock.patch.object(snap, "CALM_SECONDS", -1), self.store_of() as store:
            number = store.create("manual", 100, {})["id"]
            path.write_text("BBB")
            done = store.restore(number, 100)
            self.assertEqual(path.read_text(), "AAA")
            entry = store.entries(done["safety"])["entries"]["Projects/one.txt"]
            self.assertEqual(b"".join(store._read(entry["sha"])), b"BBB")

    def test_a_file_that_has_just_changed_is_read_again(self):
        number = self.create()["id"]
        with self.store_of() as store:
            self.assertNotIn("k", store.entries(number)["entries"]["Projects/one.txt"])

    def test_nothing_is_deleted_for_a_snapshot_that_is_damaged(self):
        number = self.create()["id"]
        self.put("New/thing.txt", "new")
        self.objects()[0].write_bytes(b"no zlib at all")
        self.put("Projects/one.txt", "changed")
        self.put("Projects/deep/two.sh", "changed, too", 0o755)
        before = look(self.home)
        for more in ((), ("without",)):
            self.assertIn("damaged; nothing was changed", self.fails("snapshot-restore", "scout", number, "100", *more))
            self.assertEqual(look(self.home), before)
        self.assertIsNone(self.ok("snapshot-list", "scout")["unfinished"])

    def test_what_was_in_a_folder_nobody_could_read_stays(self):
        then = {"entries": {"d": {"t": "d", "m": 0}}, "left_out": ["d"]}
        now = {"entries": {"d": {"t": "d", "m": 0, "o": True}, "d/a": {"t": "f", "m": 384, "sha": "x"}}, "left_out": []}
        with self.store_of() as store:
            self.assertEqual(store.plan(now, then)["delete"], [])
            self.put("d/a", "mine")
            self.put("e", "goes")
            self.assertEqual(store._sweep(then), 0)
        self.assertEqual(look(self.home), {"d": ("dir", 0o755), "d/a": ("file", 0o644, b"mine")})

    def test_a_path_that_is_too_long_blocks_nothing(self):
        here = os.getcwd()
        os.chdir(self.home)
        try:
            for _ in range(30):
                os.mkdir("x" * 200)
                os.chdir("x" * 200)
        finally:
            os.chdir(here)
        number = self.create()["id"]
        self.put("Projects/one.txt", "changed")
        self.restore(number)
        self.assertEqual((self.home / "Projects/one.txt").read_text(), "one")

    def test_no_desktop_with_a_mixture_and_no_second_time_when_it_is_done(self):
        number = self.create()["id"]
        self.put("Projects/one.txt", "changed")
        with self.store_of() as store, mock.patch.object(snap, "_place", lambda *_: os._exit(9)), self.assertRaises(snap.SnapshotError):
            store.restore(number, 100)
        self.assertIn("mixture", self.fails("desktop-start", "scout"))
        with self.store_of() as store:
            self.assertTrue(store.mixed())
            store.restore(number, 100)
            self.assertFalse(store.mixed())             # switched off here, before the desktop was started
        self.put("Projects/one.txt", "newer work")
        self.restore(number)
        self.assertEqual((self.home / "Projects/one.txt").read_text(), "newer work")
        self.assertIsNone(self.ok("snapshot-list", "scout")["unfinished"])
        self.restore(number)
        self.assertEqual((self.home / "Projects/one.txt").read_text(), "one")


class WhenItGoesWrongTests(SnapshotCase):
    def store_of(self):
        return snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0)

    def test_what_ran_before_is_written_down_first(self):
        number = self.create()["id"]
        with self.store_of() as store:
            self.assertTrue(store.mark(number, True))
        self.assertEqual(self.ok("snapshot-list", "scout")["unfinished"], number, "the grid was switched off here")
        with self.store_of() as store:
            self.assertTrue(store.mark(number, False), "it ran before the first try")
            store.settle()
            self.assertEqual(store.unfinished(), {})

    def test_another_snapshot_helps_when_the_first_cannot_be_finished(self):
        first = self.create()["id"]
        self.put("Projects/one.txt", "changed")
        with self.store_of() as store, mock.patch.object(snap, "_place", lambda *_: os._exit(9)), self.assertRaises(snap.SnapshotError):
            store.restore(first, 100)
        safety = self.listed()[0]["id"]
        for path in self.objects():
            if snap.zlib.decompress(path.read_bytes()) == b"one":
                path.unlink()
        self.assertIn("missing", self.fails("snapshot-restore", "scout", first, "100"))
        self.assertEqual(self.restore(safety)["safety"], safety)
        self.assertEqual((self.home / "Projects/one.txt").read_text(), "changed")
        self.assertIsNone(self.ok("snapshot-list", "scout")["unfinished"])

    def test_the_desktop_waits_for_it(self):
        number = self.create()["id"]
        with self.store_of() as store:
            store.mark(number, True)
            for command in ("desktop-start", "desktop-restart"):
                self.assertIn("being put back", self.fails(command, "scout"))
            self.ok("desktop-stop", "scout")
        self.ok("desktop-start", "scout")

    def test_an_upgrade_that_begins_meanwhile(self):
        number = self.create()["id"]
        self.put("Projects/one.txt", "changed")

        def refuse():
            raise RuntimeError("an upgrade")
        with self.store_of() as store, self.assertRaisesRegex(RuntimeError, "an upgrade"):
            store.restore(number, 100, begin=refuse)
        self.assertEqual((self.home / "Projects/one.txt").read_text(), "changed")
        self.assertFalse((self.home / ".cybertron-restore").exists())

    def test_many_files_are_compared_quickly(self):
        now = {"entries": {"d/%d" % n: {"t": "f", "m": 420, "sha": "a"} for n in range(60_000)}, "left_out": []}
        then = {"entries": {"d/%d" % n: {"t": "f", "m": 384, "sha": "b"} for n in range(60_000)}, "left_out": []}
        begin = snap.time.monotonic()
        with self.store_of() as store:
            self.assertEqual(len(store.plan(now, then)["files"]), 60_000)
        self.assertLess(snap.time.monotonic() - begin, 10)

    def test_a_damaged_part_changes_nothing(self):
        number = self.create()["id"]
        for path in self.home.glob("Projects/*.txt"):
            path.write_text("newer")
        before = look(self.home)
        for path in self.objects():
            path.write_bytes(snap.zlib.compress(b"something else"))
        self.assertIn("damaged", self.fails("snapshot-restore", "scout", number, "100"))
        self.assertEqual(look(self.home), before, "no rest of the preparation either")
        for path in self.objects():
            path.unlink()
        self.assertIn("missing", self.fails("snapshot-restore", "scout", number, "100"))
        self.assertEqual(look(self.home), before)

    def test_a_restore_that_was_cut_off_is_finished(self):
        before = look(self.home)
        number = self.create()["id"]
        self.put("Projects/one.txt", "changed")
        self.put("New/thing.txt", "new")
        real = snap._place
        with snap.Store(str(self.store.parent), "scout", str(self.home), min_free=0) as store:
            with mock.patch.object(snap, "_place", lambda *_: os._exit(9)), self.assertRaises(snap.SnapshotError):
                store.restore(number, 100)
        self.assertIs(snap._place, real)
        self.assertNotEqual(look(self.home), before)
        self.assertEqual(self.ok("snapshot-list", "scout")["unfinished"], number)
        self.assertIn("interrupted", self.fails("snapshot-create", "scout", "auto", "100", stdin="{}"))
        self.assertIn("needed", self.fails("snapshot-delete", "scout", number))
        self.restore(number)
        self.assertEqual(look(self.home), before)
        self.assertIsNone(self.ok("snapshot-list", "scout")["unfinished"])
        self.assertEqual([h["kind"] for h in self.listed()], ["safety", "manual"], "the way back is from before the first try")

    def test_bad_arguments(self):
        for args in (("snapshot-create", "scout", "safety", "100"), ("snapshot-create", "scout", "auto", "0"), ("snapshot-create", "scout", "auto", "1000000"),
                     ("snapshot-create", "../x", "auto", "1"), ("snapshot-restore", "scout", "../../etc", "1"), ("snapshot-delete", "scout", "x"),
                     ("snapshot-compare", "scout", "20270101-000000-zzzz"), ("snapshot-list",)):
            self.assertEqual(self.run_ctl(*args, stdin="{}")[0], 2, args)
        self.assertIn("no longer exists", self.fails("snapshot-restore", "scout", "20270101-000000-0000", "1"))
        self.fails("snapshot-list", "nobody")

    def test_paths_out_of_the_pipe_are_checked(self):
        for path in ("", "/etc/passwd", "../x", "a/../b", "a//b", "./a", "a\0b", None, 5):
            with self.assertRaises(snap.SnapshotError):
                snap.safe_path(path)
        self.assertEqual(snap.safe_path("a/..b/c"), "a/..b/c")

    def test_a_deleted_program_takes_its_snapshots_along(self):
        self.create()
        self.ok("program-delete", "scout")
        self.assertFalse(self.store.exists())

    def test_a_new_program_does_not_find_those_of_an_old_one(self):
        self.create()
        store = self.root / "var/lib/cybertron-snapshots"
        (store / "scout").rename(store / "fresh")           # as if an older version had deleted "fresh" and left its store
        self.ok("program-create", "fresh", "11")
        self.assertFalse((store / "fresh").exists())
        self.create()
        self.ok("program-create", "scout", "10")
        self.assertEqual(len(self.listed()), 1, "repairing a program keeps them")

    def test_not_while_an_upgrade_runs(self):
        number = self.create()["id"]
        folder = self.root / "var/lib/cybertron-update"
        folder.mkdir(parents=True)
        (folder / "in-progress.json").write_text(json.dumps({"state": "backing_up"}))
        self.assertIn("upgrade", self.fails("snapshot-create", "scout", "auto", "100", stdin="{}"))
        self.assertIn("upgrade", self.fails("snapshot-restore", "scout", number, "100"))


class ChildTests(unittest.TestCase):
    def who(self, who):
        done = []
        with mock.patch.object(os, "setgroups", lambda v: done.append(["groups", v])), mock.patch.object(
                os, "setgid", lambda v: done.append(["gid", v])), mock.patch.object(os, "setuid", lambda v: done.append(["uid", v])):
            with snap.Child(who, lambda pipe: pipe.send({"done": done})) as pipe:
                return pipe.take()["done"]

    def test_it_becomes_the_program_before_it_touches_a_file(self):
        self.assertEqual(self.who((1234, 2345)), [["groups", []], ["gid", 2345], ["uid", 1234]])

    def test_it_never_works_as_root(self):
        for who in ((0, 5), (5, 0), (-1, 5)):
            with self.assertRaises(snap.SnapshotError):
                self.who(who)


if __name__ == "__main__":
    unittest.main()
