"""The version before this feature on a database that was cleaned up, compacted and converted, and this version
after it (SPEC Deviations "Storage").

An upgrade that fails starts the old version again. The old code comes from the git history, as in
test_team_compat.py; without that commit (a shallow clone) there is nothing to run, and the tests are skipped.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import check_compat
from check_compat import call, grid, new_program, run_program

REPO = Path(__file__).resolve().parent.parent
# The last commit without the Storage page. Both builds share this file, and each has one of the two.
BEFORE = ("9eeaf86e789854c6d6d522ec1e4aace4d8a8264d", "e16081836a0f2bab3211abdd4c09d08bedc534d7")
MB = 1024 * 1024


class CompatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for commit in BEFORE:
            with contextlib.suppress(check_compat.Failed, OSError):
                cls.commit = check_compat.commit_of(REPO, commit)
                break
        else:
            raise unittest.SkipTest("the version to compare with is not in this clone")
        cls.tmp = Path(tempfile.mkdtemp(prefix="ct-storage-compat-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.old = check_compat.unpack(REPO, cls.commit, cls.tmp / "old")
        server = cls.old / "server" / "cybertron"
        assert (server / "app.py").is_file() and not (server / "storage.py").exists()

    def mode(self) -> int:
        """PRAGMA auto_vacuum of the file: 0 none, 2 incremental."""
        with contextlib.closing(sqlite3.connect(self.data / "grid.db")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return db.execute("PRAGMA auto_vacuum").fetchone()[0]

    def done(self, port: int) -> dict:
        end = time.monotonic() + 60
        while (shown := call(port, "GET", "/api/storage"))["job"] or shown["owed"]:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)
        return shown

    def large_card(self, port: int, program: int) -> None:
        """A tool card with long texts, as file_write leaves it."""
        call(port, "POST", "/api/programs/%d/messages" % program, {
            "text": '!tool file_write {"path": "notes.txt", "content": "%s"}\n!say written' % ("long words " * 400)})
        end = time.monotonic() + 30
        while not any(m["content"] == "written" for m in call(port, "GET", "/api/programs/%d/messages?limit=500" % program)["messages"]):
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)

    def test_the_check_that_every_release_gets(self):
        check_compat.compare(self.old, REPO, self.tmp / "grid")
        print("the previous version was %s" % self.commit)

    def test_there_and_back(self):
        self.data = self.tmp / "data"
        self.data.mkdir()
        with check_compat.model(REPO, self.tmp / "model") as model:
            with grid(self.old, self.data) as port:
                made = call(port, "POST", "/api/providers", {"name": "Main", "base_url": "http://127.0.0.1:%d/v1" % model, "model": "mock-1",
                                                             "api_key": check_compat.MODEL_KEY, "is_default": True})
                program = new_program(port, "Ada", made.get("provider", made)["id"])
                self.large_card(port, program)
                run_program(port, program, "old-one")
            self.assertEqual(self.mode(), 0)
            with contextlib.closing(sqlite3.connect(self.data / "grid.db")) as db:      # much was deleted some time ago
                db.execute("INSERT INTO approvals(program_id, args) VALUES(0, ?)", ("x" * 8 * MB,))
                db.commit()
                db.execute("DELETE FROM approvals WHERE program_id=0")
                db.commit()
            full = (self.data / "grid.db").stat().st_size

            # This version: clean up, and give the space back, which converts the file.
            with grid(REPO, self.data) as port:
                shown = call(port, "GET", "/api/storage")
                self.assertEqual((shown["database"]["converted"], shown["database"]["mode"]), (False, "full"))
                plan = call(port, "POST", "/api/storage/preview", {"days": {"details": 0, "pictures": 0, "attached": 0}})
                self.assertGreaterEqual(plan["totals"]["details"]["count"], 1)
                call(port, "POST", "/api/storage/cleanup", {"plan": plan["plan"], "compact": False})
                self.done(port)
                call(port, "POST", "/api/storage/compact")
                shown = self.done(port)
                self.assertEqual((shown["results"][-1]["outcome"], shown["database"]["converted"]), ("done", True))
                chat = call(port, "GET", "/api/programs/%d/messages?limit=500" % program)["messages"]
                run_program(port, program, "new-one")
            self.assertEqual(self.mode(), 2)
            self.assertLess((self.data / "grid.db").stat().st_size, full - 7 * MB)

            # The older one shows the same chat, with the shortened card, and works.
            with grid(self.old, self.data) as port:
                seen = call(port, "GET", "/api/programs/%d/messages?limit=500" % program)["messages"]
                self.assertEqual([(m["id"], m["content"], (m["tool"] or {}).get("result")) for m in seen[:len(chat)]],
                                 [(m["id"], m["content"], (m["tool"] or {}).get("result")) for m in chat])
                short = next(m["tool"] for m in seen if (m["tool"] or {}).get("name") == "file_write")
                self.assertIn("more characters removed to save space", short["args"]["content"])
                check_compat.enter_key_again(port, self.old)
                run_program(port, program, "old-two")
                second = new_program(port, "Ben", made.get("provider", made)["id"])
                run_program(port, second, "old-ben")
                call(port, "POST", "/api/programs/%d/reset" % second)
                call(port, "DELETE", "/api/programs/%d" % second)
            self.assertEqual(self.mode(), 2)                # it does not know the mode, and keeps it

            with grid(REPO, self.data) as port:             # and this one again
                shown = call(port, "GET", "/api/storage")
                self.assertEqual((shown["database"]["converted"], shown["settings"]["auto"], shown["settings"]["limit"]), (True, True, False))
                self.assertEqual(call(port, "POST", "/api/storage/preview", {"days": {"attached": 0}})["programs"], [])
                run_program(port, program, "new-two")
        print("the previous version was %s" % self.commit)


if __name__ == "__main__":
    unittest.main()
