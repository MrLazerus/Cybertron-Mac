"""The last version without Use GPU on a database that has it, and this version after that (SPEC section 14).

An upgrade that fails starts the old version again. Its code comes from the git history and runs in a process of its own,
with a simulated grid and the fake model. Without that commit (a copy without history) the test is skipped and says so.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import check_compat
from check_compat import call, grid, new_program, run_program

from cybertron.db import Database
from cybertron.serialize import now_iso

REPO = Path(__file__).resolve().parent.parent
BEFORE_GPU = ("d612dfe9c59e0e9f764c2f5c32533b76a0768cbf", "90f4a360e335e261520dcae1d113d603e5b17420")


class CompatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for commit in BEFORE_GPU:
            with contextlib.suppress(check_compat.Failed, OSError):
                cls.commit = check_compat.commit_of(REPO, commit)
                break
        else:
            raise unittest.SkipTest("the version to compare with is not in this clone")
        cls.tmp = Path(tempfile.mkdtemp(prefix="ct-gpu-old-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.old = check_compat.unpack(REPO, cls.commit, cls.tmp / "old")
        server = cls.old / "server" / "cybertron"
        assert (server / "app.py").is_file() and not (server / "gpu.py").exists()

    def rows(self, sql):
        with contextlib.closing(sqlite3.connect(self.data / "grid.db")) as db:
            return db.execute(sql).fetchall()

    def test_the_check_that_every_release_gets(self):
        check_compat.compare(self.old, REPO, self.tmp / "grid")

    def test_there_and_back(self):
        self.data = self.tmp / "data"
        self.data.mkdir()
        with check_compat.model(REPO, self.tmp / "model") as model:
            # 1. This version: a program with the switch on, and a job.
            with grid(REPO, self.data) as port:
                provider = call(port, "POST", "/api/providers", {
                    "name": "Main", "base_url": "http://127.0.0.1:%d/v1" % model, "model": "mock-1", "api_key": check_compat.MODEL_KEY, "is_default": True})
                provider = provider.get("provider", provider)["id"]
                stays, goes = new_program(port, "Stays", provider), new_program(port, "Goes", provider)
                for program in (stays, goes):
                    self.assertTrue(call(port, "PUT", "/api/programs/%d" % program, {"host_gpu_tools": True})["program"]["host_gpu_tools"])
            db = Database(self.data / "grid.db")
            for slug in ("stays", "goes"):
                db.x("INSERT INTO gpu_jobs(job, program_slug, program_created, program_name, tool, state) "
                     "SELECT 'j-' || slug, slug, created_at, name, 'gpu_fuse', 'done' FROM programs WHERE slug=?", (slug,))
            unit = db.x("INSERT INTO team_units(name) VALUES('Coding')")
            db.x("INSERT INTO gpu_unit_budgets(unit_id, hours_per_week, updated_at) VALUES(?, 2.5, ?)", (unit, now_iso()))
            db.x("INSERT INTO gpu_unit_hours(approval, unit_id, tool, state, estimate, used, unsure, ended_at) VALUES('a1', ?, 'gpu_fuse', 'done', 0, 3600, 0, ?)",
                 (unit, now_iso()))
            db.set_setting("gpu_was_on", "1")
            db.close()
            before = self.rows("SELECT * FROM gpu_jobs ORDER BY job")

            # 2. The old version: everything works, and it puts another program in the place of one.
            with grid(self.old, self.data) as port:
                check_compat.enter_key_again(port, self.old)
                run_program(port, stays, "old-run")
                call(port, "PUT", "/api/programs/%d" % stays, {"role": "changed by the old version"})
                call(port, "DELETE", "/api/programs/%d" % goes)
                again = new_program(port, "Goes", provider)
                run_program(port, again, "old-new")
            self.assertEqual(again, goes)                   # the very same number, and the same short name
            self.assertEqual(self.rows("SELECT * FROM gpu_jobs ORDER BY job"), before)

            # 3. This version again: the switch is where it was, the new program has none, and no job of the other one.
            with grid(REPO, self.data) as port:
                programs = {p["slug"]: p for p in call(port, "GET", "/api/programs")["programs"]}
                self.assertEqual({slug: p["host_gpu_tools"] for slug, p in programs.items()}, {"stays": True, "goes": False})
                self.assertEqual(programs["stays"]["role"], "changed by the old version")
                self.assertTrue(call(port, "GET", "/api/gpu")["was_on"])
                self.assertEqual(call(port, "GET", "/api/gpu/units")["units"],
                                 [{"id": str(unit), "name": "Coding", "hours": 2.5, "used_hours": 1, "queued_hours": 0}])
                run_program(port, again, "new-run")
            self.assertEqual(self.rows("SELECT job FROM gpu_jobs JOIN programs ON slug=program_slug AND programs.created_at=program_created"), [("j-stays",)])

    def test_a_database_from_before(self):
        folder = Path(tempfile.mkdtemp(dir=self.tmp))
        with contextlib.closing(sqlite3.connect(folder / "grid.db")) as raw:
            raw.execute("CREATE TABLE programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, created_at TEXT)")
            raw.execute("INSERT INTO programs(slug, name) VALUES('scout', 'Scout')")
            raw.commit()
        for _ in range(2):
            db = Database(folder / "grid.db")
            self.assertEqual(db.one("SELECT host_gpu_tools FROM programs")["host_gpu_tools"], None)
            for table in ("gpu_jobs", "gpu_unit_budgets", "gpu_unit_hours"):
                self.assertEqual(db.q("SELECT * FROM " + table), [])
            db.close()


if __name__ == "__main__":
    unittest.main()
