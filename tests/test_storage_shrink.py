"""Giving empty space back to the disk: the helper process on real files, and what db.py does with a large
write-ahead file (SPEC 4.6, "Storage")."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cybertron import db as dbmod
from cybertron import storage_shrink
from cybertron.db import Database
from storage_support import MB, old_kind_of_file

HELPER = Path(storage_shrink.__file__)
CAN_LEAVE = hasattr(sqlite3.Connection, "setconfig")


class HelperCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-shrink-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "grid db?%.db"           # characters that mean something in a file: address

    def make(self, converted: bool, keep: int = 8, drop: int = 24) -> Database:
        if not converted:
            old_kind_of_file(self.path)
        db = Database(self.path)
        self.addCleanup(db.close)
        db.x("CREATE TABLE t(id INTEGER PRIMARY KEY, b BLOB)")
        for _ in range(keep + drop):
            db.x("INSERT INTO t(b) VALUES(?)", (os.urandom(MB),))
        db.x("DELETE FROM t WHERE id>?", (keep,))
        self.rows = db.q("SELECT id, hex(substr(b, 1, 50)) AS b FROM t ORDER BY id")
        return db

    def start(self, mode: str, seconds: float = 60, least: int = 1, folder: Path | None = None) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-I", str(HELPER), str(self.path), mode, str(folder or self.tmp / "tmp"),
                                    str(seconds), str(least)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(self.end, process)
        return process

    @staticmethod
    def end(process):
        process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()

    def lines(self, process) -> list[dict]:
        return [json.loads(line) for line in process.stdout]

    def whole(self, db: Database) -> None:
        self.assertEqual(db.q("SELECT id, hex(substr(b, 1, 50)) AS b FROM t ORDER BY id"), self.rows)
        self.assertEqual(db.one("PRAGMA integrity_check")["integrity_check"], "ok")

    def wal(self) -> int:
        try:
            return os.stat(str(self.path) + "-wal").st_size
        except OSError:
            return 0


class StepTests(HelperCase):
    def test_gives_everything_back_and_keeps_the_write_ahead_file_small(self):
        db = self.make(converted=True)
        before = db.space()
        self.assertTrue(before["converted"])
        self.assertGreater(before["free_bytes"], 20 * MB)
        process, largest = self.start("steps"), 0
        lines = []
        for line in process.stdout:
            lines.append(json.loads(line))
            largest = max(largest, self.wal())
        after = db.space()
        self.assertEqual(lines[-1], {"end": "done"})
        self.assertEqual(after["free_bytes"], 0)
        self.assertLess(os.stat(self.path).st_size, 10 * MB)
        self.assertLess(largest, 32 * MB)
        done = [line["done"] for line in lines if "done" in line]
        self.assertEqual(done, sorted(done))
        self.assertGreater(len(done), 2)
        self.whole(db)

    def test_does_nothing_to_a_file_that_is_not_converted(self):
        db = self.make(converted=False)
        before = db.space()
        self.assertEqual(self.lines(self.start("steps"))[-1]["end"], "not_converted")
        self.assertEqual({**db.space(), "wal_bytes": 0}, {**before, "wal_bytes": 0})

    def test_killed_in_the_middle_keeps_what_is_done(self):
        db = self.make(converted=True, drop=60)
        before = db.space()
        process = self.start("steps")
        for line in process.stdout:
            if json.loads(line).get("done"):
                break
        process.send_signal(signal.SIGKILL)
        process.wait()
        after = db.space()
        self.assertTrue(0 < after["free_bytes"] < before["free_bytes"], after)
        self.whole(db)

    def test_stops_when_a_reader_keeps_the_write_ahead_file_from_shrinking(self):
        db = self.make(converted=True, drop=60)
        reader = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        with mock.patch.object(storage_shrink, "WAL_LIMIT", 0):
            conn = storage_shrink.connect(str(self.path))
            self.addCleanup(conn.close)
            self.assertEqual(storage_shrink.steps(conn, str(self.path)), "reader")
        self.whole(db)


class FullTests(HelperCase):
    def test_shrinks_and_converts_an_older_file(self):
        db = self.make(converted=False)
        before = db.space()
        self.assertFalse(before["converted"])
        self.assertEqual([line.get("phase") or line["end"] for line in self.lines(self.start("full"))], ["copying", "committed"])
        after = db.space()                              # the connection of the server sees it without being opened again
        self.assertTrue(after["converted"])
        self.assertEqual(after["free_bytes"], 0)
        self.assertLess(after["bytes"], before["bytes"] / 2)
        self.assertGreater(after["wal_bytes"], 8 * MB)  # not copied back yet
        self.assertEqual(self.lines(self.start("finish"))[-1], {"end": "done"})
        self.assertEqual(self.wal(), 0)
        self.assertLess(os.stat(self.path).st_size, 10 * MB)
        self.assertFalse(list((self.tmp / "tmp").iterdir()))
        self.whole(db)

    def test_killed_at_any_moment_the_database_is_whole(self):
        db = self.make(converted=False, keep=60, drop=10)
        for pause in (0.0, 0.01, 0.03, 0.06, 0.1, 0.2):
            process = self.start("full")
            process.stdout.readline()
            time.sleep(pause)
            process.send_signal(signal.SIGKILL)
            process.wait()
            began = time.monotonic()
            db.x("UPDATE settings SET value=value")     # the server can write at once
            self.assertLess(time.monotonic() - began, 2)
            self.whole(db)
        self.assertEqual(self.lines(self.start("full"))[-1]["end"], "committed")
        self.whole(db)

    def test_the_time_is_up(self):
        self.make(converted=False)
        self.assertEqual(self.lines(self.start("full", seconds=0))[-1], {"end": "time"})

    def test_too_little_space_is_left(self):
        self.make(converted=False, keep=60)
        self.assertEqual(self.lines(self.start("full", least=2**60))[-1], {"end": "space"})

    def test_a_temporary_folder_that_cannot_be_used_is_an_error(self):
        self.make(converted=False)
        (self.tmp / "file").write_text("")
        line = self.lines(self.start("full", folder=self.tmp / "file"))[-1]
        self.assertEqual(line["end"], "error")
        self.assertIn("temporary files", line["detail"])

    def test_it_ends_when_the_server_has_gone(self):
        self.make(converted=False, keep=60)
        process = self.start("full", seconds=60)
        process.stdout.readline()
        os.kill(process.pid, signal.SIGSTOP)            # so that it is not ready before this
        process.stdin.close()
        os.kill(process.pid, signal.SIGCONT)
        self.assertIsNotNone(process.wait(20))
        process.stdin = open(os.devnull, "wb")

    def test_a_missing_database_is_not_made(self):
        self.assertEqual(self.lines(self.start("full"))[-1]["end"], "error")
        self.assertFalse(self.path.exists())


class FinishTests(HelperCase):
    def large(self, db: Database) -> None:
        db.autocheckpoint(0)
        for _ in range(20):
            db.x("INSERT INTO t(b) VALUES(?)", (os.urandom(MB),))
        self.rows = db.q("SELECT id, hex(substr(b, 1, 50)) AS b FROM t ORDER BY id")

    def test_no_write_of_the_server_waits_although_a_reader_is_in_the_way(self):
        db = self.make(converted=True)
        self.large(db)
        reader = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        process, slowest = self.start("finish"), 0.0
        while process.poll() is None:
            began = time.monotonic()
            db.x("UPDATE settings SET value=value")
            slowest = max(slowest, time.monotonic() - began)
            time.sleep(0.005)
        self.assertLess(slowest, 0.5)
        self.assertIn(self.lines(process)[-1]["end"], ("reader", "copied"))
        reader.execute("COMMIT")
        self.assertEqual(self.lines(self.start("finish"))[-1]["end"], "done")
        db.small_write()
        self.assertLess(self.wal(), MB)
        self.whole(db)

    def test_killed_in_the_middle_of_copying_back(self):
        db = self.make(converted=True)
        self.large(db)
        for pause in (0.0, 0.005, 0.01, 0.02):
            process = self.start("finish")
            process.stdout.readline()
            time.sleep(pause)
            process.send_signal(signal.SIGKILL)
            process.wait()
            self.whole(db)
        self.assertEqual(self.lines(self.start("finish"))[-1]["end"], "done")
        self.whole(db)


class DatabaseTests(HelperCase):
    """What db.py does by itself."""

    def test_a_new_file_is_converted_and_an_older_one_is_left_alone(self):
        new = Database(self.tmp / "new.db")
        self.addCleanup(new.close)
        self.assertTrue(new.space()["converted"])
        self.assertEqual(new.one("PRAGMA journal_mode")["journal_mode"], "wal")
        self.assertFalse(self.make(converted=False).space()["converted"])
        memory = Database(":memory:")
        self.addCleanup(memory.close)
        self.assertEqual(memory.space()["wal_bytes"], 0)

    def leave_large(self) -> Database:
        db = self.make(converted=True, drop=0)
        db.autocheckpoint(0)
        for _ in range(8):
            db.x("INSERT INTO t(b) VALUES(?)", (os.urandom(MB),))
        self.rows = db.q("SELECT id, hex(substr(b, 1, 50)) AS b FROM t ORDER BY id")
        self.assertGreater(self.wal(), 8 * MB)
        return db

    @unittest.skipUnless(CAN_LEAVE, "needs Connection.setconfig (Python 3.12)")
    def test_the_last_close_leaves_a_large_write_ahead_file(self):
        """SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE: closing would copy all of it back."""
        with mock.patch.object(dbmod, "WAL_LARGE", MB):
            db = self.leave_large()
            size, main = self.wal(), os.stat(self.path).st_size
            db.close()
            self.assertEqual((self.wal(), os.stat(self.path).st_size), (size, main))
            # The next start finds everything, and its first writes do not copy it back either.
            again = Database(self.path)
            self.addCleanup(again.close)
            self.assertEqual(again.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"], 0)
            self.assertGreaterEqual(self.wal(), size)
            self.whole(again)

    def test_a_small_one_is_copied_back_as_always(self):
        db = self.make(converted=True)
        db.close()
        self.assertEqual(self.wal(), 0)
        again = Database(self.path)
        self.addCleanup(again.close)
        self.assertEqual(again.one("PRAGMA wal_autocheckpoint")["wal_autocheckpoint"], 1000)

    def test_every_writing_method_asks_first(self):
        db, asked = Database(self.tmp / "new.db"), []
        self.addCleanup(db.close)
        db.before_write = lambda: asked.append(1)
        db.q("SELECT 1")
        db.one("SELECT 1")
        db.get_setting("x")
        db.space()
        self.assertEqual(asked, [])
        for write in (lambda: db.x("DELETE FROM runs"), lambda: db.set_setting("a", "b"), lambda: db.set_setting("a", None), db.small_write):
            before = len(asked)
            write()
            self.assertGreater(len(asked), before)
        before = len(asked)
        with db.tx():
            self.assertGreater(len(asked), before)


if __name__ == "__main__":
    unittest.main()
