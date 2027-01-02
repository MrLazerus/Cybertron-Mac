"""gridctl storage-usage, and the large write-ahead file that keeps an upgrade from starting (SPEC 4.4)."""

from __future__ import annotations

import os
import subprocess
import time
import unittest
from unittest import mock

from cybertron import db as dbmod
from test_vm_gridctl import GRIDCTL, GridctlCase, load_module


class UsageTests(GridctlCase):
    def setUp(self):
        super().setUp()
        self.ok("program-create", "scout", "10")
        self.ctl = load_module(self.root)
        self.home = self.ctl.P(self.ctl.home_dir("scout"))
        os.makedirs(self.home, exist_ok=True)

    def put(self, name, size):
        path = os.path.join(self.home, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"x" * size)
        return path

    def usage(self):
        return self.ok("storage-usage")["programs"]

    def test_the_parts_of_a_home_folder(self):
        self.put("work/a.bin", 400_000)
        self.put(".cybertron/chrome-profile/Default/cache", 300_000)
        self.put(".cybertron/inbox/file.pdf", 200_000)
        self.put("work/.cybertron/inbox/other", 100_000)        # only the one at the top is the inbox
        found = self.usage()["scout"]
        self.assertEqual(set(found), {"home", "browser", "inbox", "temp", "more"})
        self.assertTrue(1_000_000 <= found["home"] < 1_200_000, found)
        self.assertTrue(300_000 <= found["browser"] < 340_000, found)
        self.assertTrue(200_000 <= found["inbox"] < 240_000, found)
        self.assertEqual((found["temp"], found["more"]), (0, False))

    def test_links_are_not_followed_and_files_with_two_names_count_once(self):
        big = self.root / "elsewhere"
        big.mkdir()
        (big / "big").write_bytes(b"x" * 2_000_000)
        os.symlink(big, os.path.join(self.home, "link"))
        os.symlink(big / "big", os.path.join(self.home, "file-link"))
        first = self.put("one", 500_000)
        os.link(first, os.path.join(self.home, "two"))
        self.assertTrue(500_000 <= self.usage()["scout"]["home"] < 600_000)

    def test_a_home_folder_that_is_a_link(self):
        elsewhere = self.root / "elsewhere"
        os.rename(self.home, elsewhere)
        os.symlink(elsewhere, self.home)
        self.assertEqual(self.usage(), {})

    def test_a_folder_it_may_not_read(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("running as root")
        self.put("closed/a", 1000)
        closed = os.path.join(self.home, "closed")
        os.chmod(closed, 0)
        try:
            self.assertTrue(self.usage()["scout"]["more"])
        finally:
            os.chmod(closed, 0o700)

    def test_limits(self):
        for number in range(30):
            self.put("f%d" % number, 10)
        with mock.patch.object(self.ctl, "STORAGE_ENTRIES", 10):
            self.assertTrue(self.ctl.measure_program("scout", time.monotonic() + 20)["more"])
        deep = os.path.join(self.home, *["d"] * 12)
        os.makedirs(deep)
        with mock.patch.object(self.ctl, "STORAGE_DEPTH", 5):
            self.assertTrue(self.ctl.measure_program("scout", time.monotonic() + 20)["more"])
        self.assertFalse(self.ctl.measure_program("scout", time.monotonic() + 20)["more"])
        self.assertTrue(self.ctl.measure_program("scout", time.monotonic() - 1)["more"])

    def test_a_child_that_hangs_or_dies_is_not_an_answer(self):
        with mock.patch.object(self.ctl.Walk, "add_tree", lambda *args: time.sleep(30)):
            began = time.monotonic()
            self.assertIsNone(self.ctl.measure_program("scout", time.monotonic() - 1))
            self.assertLess(time.monotonic() - began, 5)
        with mock.patch.object(self.ctl.Walk, "add_tree", side_effect=RuntimeError):
            self.assertIsNone(self.ctl.measure_program("scout", time.monotonic() + 20))

    def test_a_child_that_cannot_be_ended_is_left_behind(self):
        real = os.waitpid
        with mock.patch.object(self.ctl.os, "waitpid", lambda pid, how: (0, 0) if how == os.WNOHANG else self.fail("it waits for ever")):
            began = time.monotonic()
            self.assertIsNotNone(self.ctl.measure_program("scout", time.monotonic() + 20))
            self.assertLess(time.monotonic() - began, 10)
        real(-1, 0)

    def test_only_numbers_are_accepted_from_the_child(self):
        for answer in (b"1 2 3 4\n", b"1 2 3 4 5\n", b'{"home": 1}\n', b"1 2 3 4 0\n\n", b"-1 2 3 4 0\n"):
            self.assertIsNone(self.ctl.STORAGE_ANSWER_RE.fullmatch(answer), answer)

    def test_it_takes_no_argument_and_changes_nothing(self):
        self.assertEqual(self.run_ctl("storage-usage", "scout")[0], 2)
        self.assertNotIn("storage-usage", self.ctl.MUTATING)
        before = sorted(str(p) for p in self.root.rglob("*") if p.name != ".storage-usage.lock")
        self.usage()
        self.assertEqual(sorted(str(p) for p in self.root.rglob("*") if p.name != ".storage-usage.lock"), before)
        lock = self.root / "etc/cybertron/.storage-usage.lock"
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_one_at_a_time(self):
        self.usage()
        import fcntl
        with open(self.root / "etc/cybertron/.storage-usage.lock", "r+b") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIn("measured already", self.fails("storage-usage"))
        self.usage()

    def test_it_is_described(self):
        done = subprocess.run(["grep", "-c", "storage-usage", str(GRIDCTL)], stdout=subprocess.PIPE, check=True)
        self.assertGreater(int(done.stdout), 1)
        self.assertIn("  storage-usage ", self.ctl.USAGE)


class TidyingTests(GridctlCase):
    def test_the_number_is_the_one_of_the_server(self):
        self.assertEqual(load_module(self.root).WAL_LARGE, dbmod.WAL_LARGE)

    def test_no_upgrade_starts_with_a_large_write_ahead_file(self):
        ctl = load_module(self.root)
        wal = self.root / "var/lib/cybertron/grid.db-wal"
        ctl.refuse_while_tidying()                              # no database at all
        wal.parent.mkdir(parents=True)
        with open(wal, "wb") as handle:
            handle.truncate(ctl.WAL_LARGE)
        ctl.refuse_while_tidying()
        os.truncate(wal, ctl.WAL_LARGE + 1)
        with self.assertRaisesRegex(ctl.GridError, "still tidying its data file"):
            ctl.refuse_while_tidying()
        with mock.patch.object(ctl, "require_update_allowed"), self.assertRaisesRegex(ctl.GridError, "still tidying"):
            ctl.cmd_update_apply("v0.3.0")


if __name__ == "__main__":
    unittest.main()
