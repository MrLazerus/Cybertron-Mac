"""scripts/check_compat.py: an older version on the data of a newer one.

Real servers with a simulated grid and the fake model. The newer version here is this repository, or a
copy of it with a change that an older version cannot live with.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check_compat
from cybertron_common import release
from release_support import write_tree

REPO = Path(__file__).resolve().parent.parent
GIT = shutil.which("git")


class CompatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-compat-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def changed_copy(self, name: str, old: str, new: str) -> Path:
        """This repository with one change in the server."""
        tree = self.tmp / "changed"
        for folder in ("common", "server", "programd", "web", "scripts"):
            shutil.copytree(REPO / folder, tree / folder, ignore=shutil.ignore_patterns("__pycache__"))
        path = tree / "server" / "cybertron" / name
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1)
        path.write_text(text.replace(old, new), encoding="utf-8")
        return tree

    def with_sql_at_the_end(self, sql: str) -> Path:
        """A version that does this to the database when it stops."""
        return self.changed_copy(
            "__main__.py", "    web.run_app(app, host=",
            "    import atexit, sqlite3\n"
            "    path = os.path.join(os.environ['CYBERTRON_DATA'], 'grid.db')\n"
            "    atexit.register(lambda: sqlite3.connect(path).executescript(%r))\n"
            "    web.run_app(app, host=" % sql)

    def problem(self, new: Path) -> str:
        with self.assertRaises(check_compat.Failed) as caught:
            check_compat.compare(REPO, new, self.tmp / "grid")
        return str(caught.exception)

    def test_this_version_with_itself(self):
        check_compat.compare(REPO, REPO, self.tmp / "grid")

    def test_a_column_the_old_version_needs(self):
        text = self.problem(self.with_sql_at_the_end("ALTER TABLE routines RENAME COLUMN schedule TO plan"))
        self.assertRegex(text, r"\Athe old version on the data of the new one: routine \d+ \(program \d+\) is different")

    def test_data_the_old_version_shows_differently(self):
        text = self.problem(self.with_sql_at_the_end("UPDATE messages SET content = NULL WHERE role = 'assistant'"))
        self.assertRegex(text, r"\Athe old version on the data of the new one: message \d+ \(program \d+\) is different")

    def test_data_the_new_version_loses(self):
        new = self.changed_copy("db.py", "        self._conn.executescript(SCHEMA)\n",
                                '        self._conn.executescript(SCHEMA)\n        self._conn.execute("DELETE FROM routines")\n')
        self.assertRegex(self.problem(new), r"\Athe new version on the data of the old one: routine \d+ \(program \d+\) is missing")

    def test_a_lost_key_of_a_provider(self):
        text = self.problem(self.with_sql_at_the_end("UPDATE providers SET api_key = ''"))
        self.assertRegex(text, r"\Athe old version on the data of the new one: provider \d+ is different")

    def test_rights_the_old_version_understands_differently(self):
        """The old version would take an unknown mode for "act without asking"."""
        text = self.problem(self.with_sql_at_the_end("UPDATE programs SET approval_mode = 'confirm' WHERE approval_mode = 'ask'"))
        self.assertRegex(text, r"\Athe old version on the data of the new one: program \d+ is different")

    def test_a_kill_switch_that_is_forgotten(self):
        text = self.problem(self.with_sql_at_the_end("DELETE FROM settings WHERE key = 'kill'"))
        self.assertEqual(text, "the old version on the data of the new one: kill switch is different")

    def test_what_a_rollback_must_bring_back(self):
        """Everything from the database as before, and the texts of the brain files, which are not in it, as after."""
        before = {"kill switch": False, "program 1": ["first"], "program 2": ["second"], "message 7 (program 1)": ["hi"],
                  "brain file A.md (program 1)": ("old", "always", False, None),
                  "brain file S.md (shared)": ("old", "always", True, [1])}
        after = {"kill switch": True, "program 1": ["renamed"], "program 2": ["second"], "program 12": ["third"],
                 "message 7 (program 1)": ["hi"], "message 8 (program 1)": ["more"],
                 "brain file A.md (program 1)": ("new", "reference", True, None),
                 "brain file S.md (shared)": ("new", "reference", True, None),
                 "brain file B.md (program 2)": ("added", "always", False, None),
                 "brain file C.md (program 12)": ("of a program that is gone again", "always", True, None)}
        self.assertEqual(check_compat.after_rollback(before, after), {
            "kill switch": False, "program 1": ["first"], "program 2": ["second"], "message 7 (program 1)": ["hi"],
            "brain file A.md (program 1)": ("new", "always", False, None),
            "brain file S.md (shared)": ("new", "always", True, [1]),
            "brain file B.md (program 2)": ("added", "reference", True, None)})

    def test_a_fresh_grid_the_old_version_cannot_use(self):
        """A table that only differs when the new version makes it, so taking over an old grid shows nothing."""
        new = self.changed_copy("db.py", "slug TEXT UNIQUE, name TEXT, role TEXT, color TEXT,",
                                "slug TEXT UNIQUE, name TEXT, role TEXT, color TEXT, later TEXT NOT NULL DEFAULT 'x' CHECK(id < 3),")
        self.assertTrue(self.problem(new).startswith("the old version on a grid the new one made: "))

    def test_a_version_that_does_not_start(self):
        start = "def main(argv: list[str] | None = None) -> int:\n"
        text = self.problem(self.changed_copy("__main__.py", start, start + "    raise SystemExit('broken on purpose')\n"))
        self.assertEqual(text, "the new version on the data of the old one: the server does not start:\n    broken on purpose")

    def test_the_last_step_uses_the_copy_of_the_database(self):
        with mock.patch.object(check_compat, "put_back"):
            text = self.problem(REPO)
        self.assertTrue(text.startswith("the old version after a rollback: "), text)

    def test_copy_and_put_back(self):
        """Also with a write-ahead log of the newer data, which SQLite would otherwise replay into the copy."""
        database, copy = self.tmp / "grid.db", self.tmp / "copy.db"
        with contextlib.closing(sqlite3.connect(database)) as open_one:
            open_one.execute("PRAGMA journal_mode=WAL")
            open_one.execute("CREATE TABLE t(x)")
            open_one.execute("INSERT INTO t VALUES('before')")
            open_one.commit()
            check_compat.copy_database(database, copy)
            self.assertFalse(Path(str(copy) + "-wal").exists())
            open_one.execute("UPDATE t SET x='after'")
            open_one.commit()
            log = Path(str(database) + "-wal").read_bytes()
        Path(str(database) + "-wal").write_bytes(log)
        check_compat.put_back(copy, database)
        self.assertFalse(Path(str(database) + "-wal").exists())
        with contextlib.closing(sqlite3.connect(database)) as again:
            self.assertEqual(again.execute("SELECT x FROM t").fetchall(), [("before",)])

    def test_a_port_that_was_just_taken(self):
        """Something else can take the port before the server does. That is no problem of a version."""
        with socket.create_server(("127.0.0.1", 0)) as taken, \
                mock.patch.object(check_compat, "free_port", side_effect=[taken.getsockname()[1], check_compat.free_port()]):
            with check_compat.grid(REPO, self.tmp / "data") as port:
                self.assertNotEqual(port, taken.getsockname()[1])
        with socket.create_server(("127.0.0.1", 0)) as taken, \
                mock.patch.object(check_compat, "free_port", return_value=taken.getsockname()[1]) as asked:
            with self.assertRaisesRegex(check_compat.Failed, "(?i)address already in use"):
                with check_compat.grid(REPO, self.tmp / "data"):
                    self.fail("started on a port that was taken")
            self.assertEqual(asked.call_count, 3)

    def test_an_old_version_that_does_not_work_here(self):
        """Says nothing about the new version, so nobody is told to raise min_from because of it."""
        start = "def main(argv: list[str] | None = None) -> int:\n"
        old = self.changed_copy("__main__.py", start, start + "    raise SystemExit('no aiohttp here')\n")
        with self.assertRaisesRegex(check_compat.NotChecked, "the old version on its own data: .*\n.*no aiohttp here"):
            check_compat.compare(old, REPO, self.tmp / "grid")

    def test_sigterm_ends_the_test_servers_too(self):
        folder = self.tmp / "server"
        folder.mkdir()
        script = ("import contextlib, os, sys, time; from pathlib import Path; sys.path[:0] = [%r, %r]\n"
                  "import check_compat\n"
                  "check_compat.stop_everything_on_sigterm()\n"
                  "with check_compat.process('x', ['/bin/sh', '-c', 'echo $$ > number; exec sleep 60'], {}, Path(%r),\n"
                  "                          lambda: time.sleep(0.5)):\n"
                  "    print('ready', flush=True)\n"
                  "    time.sleep(60)\n" % (str(REPO / "scripts"), str(REPO / "common"), str(folder)))
        with subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True) as running:
            self.assertEqual(running.stdout.readline(), "ready\n")
            number = int((folder / "number").read_text())
            os.kill(number, 0)
            running.terminate()
            self.assertEqual(running.wait(30), 128 + signal.SIGTERM)
        with self.assertRaises(ProcessLookupError):
            os.kill(number, 0)
        for name in ("check_compat.py", "make_release.py"):
            start = (REPO / "scripts" / name).read_text().split('if __name__ == "__main__":\n')[1]
            self.assertRegex(start, r"\A    (check_compat\.)?stop_everything_on_sigterm\(\)\n    sys\.exit\(main\(\)\)\n\Z")


@unittest.skipUnless(GIT, "git not available")
class TagTests(unittest.TestCase):
    """Which versions are compared, and what is made of the results. ``compare`` itself is replaced."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-compat-tags-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.git("init", "-q", "-b", "main")
        self.said: list[str] = []

    def git(self, *arguments: str) -> None:
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", HOME=str(self.tmp))
        subprocess.run([GIT, "-C", str(self.tmp), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
                       env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def commit(self, version: str, tag: bool = True, min_from: str = "0.2.0", layout: int = 2) -> None:
        write_tree(self.tmp, version, layout=layout)
        limits = self.tmp / check_compat.LIMITS_FILE
        limits.parent.mkdir(parents=True, exist_ok=True)
        limits.write_text(json.dumps({"min_from": min_from, "min_updater": "0.2.0",
                                      "launcher_min": {"mac": "0.2.0", "windows": "0.2.0"}}))
        self.git("add", ".")
        self.git("commit", "-q", "--allow-empty", "-m", version)
        if tag:
            self.git("tag", "-a", "-m", version, "v" + version)

    def run_main(self, *arguments: str, results: dict | None = None) -> tuple[int, list[str], str]:
        """(exit status, versions compared, output). ``results``: the errors to raise, by version."""
        compared = []

        def compare(old, new, folder):
            version = release.describe_tree(release.folder_reader(old)).version
            compared.append(version)
            if version in (results or {}):
                raise results[version]

        out = io.StringIO()
        with mock.patch.object(check_compat, "compare", compare), mock.patch.object(check_compat, "REPO", self.tmp), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            status = check_compat.main(list(arguments))
        return status, compared, out.getvalue()

    def test_every_earlier_release(self):
        for version in ("0.2.0", "0.9.0", "0.10.0"):
            self.commit(version)
        self.git("tag", "v0.9.0-rc1")
        self.git("tag", "vacation")
        self.commit("0.11.0", tag=False)
        self.assertEqual(self.run_main()[:2], (0, ["0.2.0", "0.9.0", "0.10.0"]))
        self.assertEqual(self.run_main("--from", "0.9.0")[:2], (0, ["0.9.0", "0.10.0"]))
        self.assertEqual(self.run_main("--new", "v0.9.0")[:2], (0, ["0.2.0"]))
        status, compared, out = self.run_main("--new", "v0.2.0")
        self.assertEqual((status, compared), (0, []))
        self.assertIn("nothing: its history has no release from 0.2.0 on", out)
        # versions that cannot upgrade directly do not matter, unless somebody asks for them
        self.commit("0.11.0", tag=False, min_from="0.10.0")
        self.assertEqual(self.run_main()[:2], (0, ["0.10.0"]))
        self.assertEqual(self.run_main("--from", "0.2.0")[:2], (0, ["0.2.0", "0.9.0", "0.10.0"]))

    def test_work_on_the_next_version_before_its_number_is_raised(self):
        self.commit("0.2.0")
        self.commit("0.2.0", tag=False)
        self.assertEqual(self.run_main()[:2], (0, ["0.2.0"]))

    def test_another_layout(self):
        """Its installations refuse the new version from the web, and a new layout may have moved the data."""
        self.commit("0.2.0")
        self.commit("0.3.0", tag=False, layout=3)
        status, compared, out = self.run_main()
        self.assertEqual((status, compared), (0, []))
        self.assertIn("another layout and cannot upgrade from the web: v0.2.0\n", out)
        self.assertIn("nothing: its history has no release from 0.2.0 on with its layout", out)
        self.commit("0.3.0", layout=3)
        self.commit("0.4.0", tag=False, layout=3)
        self.assertEqual(self.run_main()[:2], (0, ["0.3.0"]))

    def test_tags_outside_the_history(self):
        self.commit("0.2.0")
        self.git("switch", "-q", "-c", "elsewhere")
        self.commit("0.2.1")
        self.git("switch", "-q", "main")
        self.commit("0.3.0", tag=False)
        self.assertEqual(self.run_main()[:2], (0, ["0.2.0"]))

    def test_failures_are_reported(self):
        for version in ("0.2.0", "0.3.0", "0.4.0"):
            self.commit(version)
        status, compared, out = self.run_main(results={"0.2.0": check_compat.Failed("it is broken")})
        self.assertEqual((status, compared), (1, ["0.2.0", "0.3.0"]))
        self.assertIn("v0.2.0 FAILED: it is broken", out)
        self.assertIn("v0.3.0 works with the data of the new version", out)
        status, _, out = self.run_main(results={"0.3.0": check_compat.NotChecked("no aiohttp")})
        self.assertEqual(status, 1)
        self.assertIn("error: v0.3.0 could not be checked. This says nothing about the new version yet: no aiohttp", out)
        self.assertEqual(self.run_main("--new", "missing")[0], 1)


if __name__ == "__main__":
    unittest.main()
