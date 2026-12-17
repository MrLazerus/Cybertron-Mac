"""Program picture: program_avatars, GET/PUT/DELETE /api/programs/{id}/avatar, Program.avatar_version
(SPEC Deviations "Program picture")."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import Harness  # noqa: E402
from test_pictures import GIF, JPEG, SVG, padded_png, webp  # noqa: E402

from cybertron import programs as programs_mod  # noqa: E402
from cybertron.programd_client import make_png  # noqa: E402
from cybertron.db import Database  # noqa: E402

H = {"X-Cybertron": "1"}
PNG = make_png(128, 128)
PNG2 = make_png(128, 128, accent=(255, 120, 0))

# The programs table as builds before the picture created it (position already there).
OLD_PROGRAMS = (
    "CREATE TABLE programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, role TEXT, color TEXT, "
    "provider_id INTEGER, model TEXT, approval_mode TEXT, allowed_tools TEXT, allow_sudo INTEGER, "
    "allow_internet INTEGER, max_steps INTEGER, display INTEGER UNIQUE, paused INTEGER, created_at TEXT, "
    "last_activity_at TEXT, brain_review TEXT DEFAULT 'off', position INTEGER);"
)


def version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


class MigrationTests(unittest.TestCase):
    def test_old_database_gains_column_and_table_and_nothing_else_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "grid.db")
            old = sqlite3.connect(path)
            old.executescript(OLD_PROGRAMS + "INSERT INTO programs(id, slug, name, display, position) VALUES(1, 'a', 'A', 10, 1);")
            old.commit()
            old.close()
            db = Database(path)
            self.assertIn("avatar_version", {r["name"] for r in db.q("PRAGMA table_info(programs)")})
            self.assertEqual(db.q("SELECT id, position, avatar_version FROM programs"),
                             [{"id": 1, "position": 1, "avatar_version": None}])
            self.assertEqual(db.q("SELECT * FROM program_avatars"), [])
            # Repairs on start: a picture of a program that is gone goes, the version follows the table.
            db.x("INSERT INTO program_avatars(program_id, mime, data, version) VALUES(1, 'image/png', ?, 'v1')", (PNG,))
            db.x("INSERT INTO program_avatars(program_id, mime, data, version) VALUES(9, 'image/png', ?, 'v9')", (PNG,))
            db.close()
            db = Database(path)
            self.assertEqual([r["program_id"] for r in db.q("SELECT program_id FROM program_avatars")], [1])
            self.assertEqual(db.one("SELECT avatar_version FROM programs WHERE id=1")["avatar_version"], "v1")
            db.close()


class CheckTests(unittest.TestCase):
    def test_accepted_and_refused(self):
        for data in (PNG, JPEG, webp("VP8 ", 128, 128), webp("VP8L", 512, 512)):
            programs_mod.check_avatar(data)
        for data, why in ((GIF, "PNG, JPEG or WebP"), (SVG, "PNG, JPEG or WebP"), (b"hello", "PNG, JPEG or WebP"),
                          (PNG[:40], "cannot be used"), (webp("VP8L", 513, 10), "513x10"),
                          (padded_png(1000, 600, 600), "600x600")):
            with self.assertRaises(programs_mod.ApiError) as cm:
                programs_mod.check_avatar(data)
            self.assertEqual(cm.exception.status, 400)
            self.assertIn(why, cm.exception.message)
        with self.assertRaises(programs_mod.ApiError) as cm:
            programs_mod.check_avatar(padded_png(200 * 1024 + 1))
        self.assertEqual(cm.exception.status, 413)
        programs_mod.check_avatar(padded_png(200 * 1024))


class AvatarApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        self.call = self.h.call

    async def asyncTearDown(self):
        await self.h.close()

    async def put(self, program_id, data, *, headers=None, expect=200):
        resp = await self.h.client.put(f"/api/programs/{program_id}/avatar", data=data,
                                       headers=dict(H, **{"Content-Type": "image/png"}) if headers is None else headers)
        body = await resp.text()
        self.assertEqual(resp.status, expect, body[:300])
        return json.loads(body) if body else None

    def frames(self, sub):
        out = []
        while not sub.queue.empty():
            out.append(sub.queue.get_nowait())
        return out

    async def test_upload_serve_replace_remove(self):
        program = await self.h.make_program("Alpha")
        self.assertIsNone(program["avatar_version"])
        await self.call("GET", f"/api/programs/{program['id']}/avatar", expect=404)

        sub = self.h.ctx.events.subscribe()
        out = await self.put(program["id"], PNG)
        self.assertEqual(out["program"]["avatar_version"], version(PNG))
        updated = [f for f in self.frames(sub) if f.startswith(b"event: program.updated\n")]
        self.assertTrue(updated)
        self.assertEqual(json.loads(updated[-1].split(b"data: ", 1)[1])["program"]["avatar_version"], version(PNG))

        # The program JSON carries the version, never the bytes.
        listed = (await self.call("GET", "/api/programs"))["programs"][0]
        self.assertEqual(listed["avatar_version"], version(PNG))
        self.assertLess(len(json.dumps(listed)), 4000)
        state = await self.call("GET", "/api/state")
        self.assertEqual(state["programs"][0]["avatar_version"], version(PNG))

        resp = await self.h.client.get(f"/api/programs/{program['id']}/avatar", headers=H)
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.read(), PNG)
        self.assertEqual(resp.headers["Content-Type"], "image/png")
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp.headers["Content-Security-Policy"], "default-src 'none'; sandbox")
        self.assertEqual(resp.headers["Content-Disposition"], "inline")
        self.assertEqual(resp.headers["Cache-Control"], "private, no-cache")
        self.assertEqual(resp.headers["ETag"], '"%s"' % version(PNG))
        again = await self.h.client.get(f"/api/programs/{program['id']}/avatar",
                                        headers=dict(H, **{"If-None-Match": resp.headers["ETag"]}))
        self.assertEqual((again.status, await again.read()), (304, b""))

        # A new picture: new version, the old ETag no longer matches.
        out = await self.put(program["id"], JPEG, headers=dict(H, **{"Content-Type": "image/svg+xml"}))
        self.assertEqual(out["program"]["avatar_version"], version(JPEG))
        changed = await self.h.client.get(f"/api/programs/{program['id']}/avatar",
                                          headers=dict(H, **{"If-None-Match": resp.headers["ETag"]}))
        self.assertEqual(changed.status, 200)
        self.assertEqual(changed.headers["Content-Type"], "image/jpeg")
        self.assertEqual(await changed.read(), JPEG)

        out = await self.call("DELETE", f"/api/programs/{program['id']}/avatar")
        self.assertIsNone(out["program"]["avatar_version"])
        await self.call("GET", f"/api/programs/{program['id']}/avatar", expect=404)
        await self.call("DELETE", f"/api/programs/{program['id']}/avatar")      # removing none is fine

        actions = [e["action"] for e in (await self.call("GET", "/api/audit"))["entries"]]
        self.assertEqual(actions.count("program.avatar"), 2)
        self.assertEqual(actions.count("program.avatar_remove"), 1)

    async def test_refused_uploads_change_nothing(self):
        program = await self.h.make_program("Alpha")
        await self.put(program["id"], PNG)
        for data, status in ((GIF, 400), (SVG, 400), (b"", 400), (PNG[:50], 400),
                             (webp("VP8X", 1024, 1024), 400), (padded_png(300 * 1024), 413)):
            out = await self.put(program["id"], data, expect=status)
            self.assertIn("error", out)
        self.assertEqual((await self.call("GET", f"/api/programs/{program['id']}"))["avatar_version"], version(PNG))
        # CSRF header required for both mutating routes; unknown program is 404.
        await self.put(program["id"], PNG2, headers={}, expect=403)
        await self.call("DELETE", f"/api/programs/{program['id']}/avatar", headers={}, expect=403)
        await self.put(999, PNG, expect=404)
        await self.call("GET", "/api/programs/999/avatar", expect=404)
        self.assertEqual((await self.call("GET", f"/api/programs/{program['id']}"))["avatar_version"], version(PNG))

    async def test_needs_login(self):
        program = await self.h.make_program("Alpha")
        await self.put(program["id"], PNG)
        await self.h.call("POST", "/api/logout", {})
        resp = await self.h.client.get(f"/api/programs/{program['id']}/avatar")
        self.assertEqual(resp.status, 401)

    async def test_deleting_the_program_deletes_the_picture(self):
        a = await self.h.make_program("Alpha")
        b = await self.h.make_program("Beta")
        await self.put(a["id"], PNG)
        await self.put(b["id"], PNG2)
        await self.call("DELETE", f"/api/programs/{a['id']}")
        self.assertEqual([r["program_id"] for r in self.h.ctx.db.q("SELECT program_id FROM program_avatars")], [b["id"]])
        c = await self.h.make_program("Gamma")
        self.assertIsNone(c["avatar_version"])


if __name__ == "__main__":
    unittest.main()
