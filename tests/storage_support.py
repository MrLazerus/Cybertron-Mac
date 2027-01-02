"""Shared by the storage tests (not a test module itself): a server with programs whose data has known sizes."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from test_foundation_support import H, FakeRuntime

from aiohttp.test_utils import TestClient, TestServer
from cybertron import db as dbmod
from cybertron import storage as storagemod
from cybertron.app import create_app

MB = 1024 * 1024

# Stands in for storage_shrink.py: holds the write lock, as a VACUUM does, until it is killed.
HOLDING = """
import json, os, sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
mode = sys.argv[2]
if mode == "full":
    conn.execute("BEGIN IMMEDIATE")
os.write(1, (json.dumps({"phase": "copying"}) + "\\n").encode())
if mode == "finish":
    os.write(1, (json.dumps({"end": "done"}) + "\\n").encode()); os._exit(0)
open(sys.argv[3] + "-" + mode, "w").close()
time.sleep(60)
"""


def ago(days: float) -> str:
    at = datetime.now(timezone.utc) - timedelta(days=days)
    return at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def card(number: int, size: int = 3000, **more) -> str:
    return json.dumps({"call_id": "call_%d" % number, "name": "shell", "args": {"command": "echo %d" % number}, "status": "ok",
                       "result": "r" * size, "has_image": False, **more}, separators=(",", ":"))


class Filler:
    """Writes rows as the runtime does, with a time of our choice."""

    def __init__(self, db):
        self.db = db

    def program(self, name: str) -> int:
        slug = name.lower()
        number = len(self.db.q("SELECT id FROM programs"))
        return self.db.x("INSERT INTO programs(slug, name, role, color, approval_mode, allowed_tools, allow_sudo, allow_internet, "
                         "max_steps, display, paused, created_at, position) VALUES(?,?,'','cyan','auto','[]',0,1,80,?,0,?,?)",
                         (slug, name, 10 + number, ago(400), number + 1))

    def message(self, program: int, days: float, content: str = "hello", kind: str = "text", tool: str | None = None,
                image: bytes | None = None, run: int | None = None) -> int:
        return self.db.x("INSERT INTO messages(program_id, run_id, role, kind, content, reasoning, tool, source, image, created_at) "
                         "VALUES(?,?,?,?,?,'',?,'user',?,?)", (program, run, "tool" if tool else "user", kind, content, tool, image, ago(days)))

    def card(self, program: int, days: float, size: int = 3000, image: bytes | None = None, run: int | None = None, **more) -> int:
        return self.message(program, days, "", "tool_call", card(0, size, **more), image, run)

    def attached(self, program: int, days: float, size: int = 5000) -> tuple[int, int]:
        mid = self.message(program, days, "look at this")
        return mid, self.db.x("INSERT INTO message_images(message_id, program_id, position, mime, name, size, data, created_at) "
                              "VALUES(?,?,0,'image/png','a.png',?,?,?)", (mid, program, size, b"p" * size, ago(days)))

    def history(self, program: int, **msg) -> int:
        return self.db.x("INSERT INTO history(program_id, run_id, msg, created_at) VALUES(?,1,?,?)", (program, json.dumps(msg), ago(0)))

    def empty_space(self, megabytes: int) -> None:
        """Write this much, and delete it again."""
        with self.db.tx():
            first = self.db.x("INSERT INTO approvals(program_id, args) VALUES(0, '')")
            for _ in range(megabytes):
                self.db.x("INSERT INTO approvals(program_id, args) VALUES(0, ?)", ("x" * MB,))
        self.db.x("DELETE FROM approvals WHERE id>=?", (first,))


def old_kind_of_file(path: Path) -> None:
    """As a version before this feature has made it: not in incremental mode."""
    import sqlite3
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()


class StorageCase(unittest.IsolatedAsyncioTestCase):
    converted = True
    auth_mode = "none"
    runtime = FakeRuntime

    async def asyncSetUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-storage-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "web").mkdir()
        (self.tmp / "web" / "index.html").write_text("<!doctype html>")
        (self.tmp / "data").mkdir()
        (self.tmp / "token").write_text("setup-token-for-tests\n")
        if not self.converted:
            old_kind_of_file(self.tmp / "data" / "grid.db")
        self.client = None
        self.addAsyncCleanup(self.stop)
        await self.boot()

    async def boot(self):
        self.app = create_app(data_dir=self.tmp / "data", web_dir=self.tmp / "web", novnc_dir=self.tmp / "web", fake=True,
                              runtime_factory=self.runtime, setup_token_file=self.tmp / "token", auth_mode=self.auth_mode)
        self.ctx = self.app["ctx"]
        self.db, self.storage = self.ctx.db, self.ctx.storage
        self.storage.look_seconds = 0.05
        self.storage.worth = {"steps": MB, "full": MB}
        self.storage.keep_free = 1
        self.storage.spare = 1
        self.fill = Filler(self.db)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def stop(self):
        if self.client is not None:
            await self.client.close()
            self.client = None

    async def call(self, method, path, body=None, expect=200, headers=None):
        answer = await self.client.request(method, path, json=body, headers=H if headers is None else headers)
        text = await answer.text()
        self.assertEqual(answer.status, expect, "%s %s: %s" % (method, path, text[:300]))
        return json.loads(text) if text else None

    async def until(self, check, what="", seconds=20.0):
        end = time.monotonic() + seconds
        while not check():
            if time.monotonic() > end:
                self.fail("it never came to this: %s" % what)
            await asyncio.sleep(0.01)

    async def job_done(self, seconds=20.0):
        await self.until(lambda: self.storage.job is None, "the job has ended", seconds)
        return self.storage.results[-1] if self.storage.results else None

    def audit(self, prefix="storage."):
        return [(e["action"], json.loads(e["detail"]) if e["detail"] else None)
                for e in reversed(self.ctx.audit.entries()) if e["action"].startswith(prefix)]

    def holding_helper(self):
        """A full run that copies until something ends it. Returns what waits until it holds the write lock."""
        script = self.tmp / "holding.py"
        script.write_text(HOLDING)
        patch = mock.patch.object(storagemod, "HELPER", script)
        patch.start()
        self.addCleanup(patch.stop)
        return lambda: self.until((self.tmp / "data" / "storage-tmp-full").exists, "the helper copies")

    def large_from(self, size: int):
        """What counts as a large write-ahead file."""
        patch = mock.patch.object(dbmod, "WAL_LARGE", size)
        patch.start()
        self.addCleanup(patch.stop)
