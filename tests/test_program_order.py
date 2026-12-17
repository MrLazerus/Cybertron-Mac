"""Order of the program list: programs.position, PUT /api/programs/order, programs.reordered (SPEC §4.3)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import Harness  # noqa: E402

from cybertron.db import Database  # noqa: E402

# The programs table as builds before the position column created it.
OLD_PROGRAMS = (
    "CREATE TABLE programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, role TEXT, color TEXT, "
    "provider_id INTEGER, model TEXT, approval_mode TEXT, allowed_tools TEXT, allow_sudo INTEGER, "
    "allow_internet INTEGER, max_steps INTEGER, display INTEGER UNIQUE, paused INTEGER, created_at TEXT, "
    "last_activity_at TEXT, brain_review TEXT DEFAULT 'off');"
)


class MigrationTests(unittest.TestCase):
    def test_existing_programs_keep_their_order_and_reopening_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "grid.db")
            old = sqlite3.connect(path)
            old.executescript(OLD_PROGRAMS + "".join(
                f"INSERT INTO programs(id, slug, name, display) VALUES({i}, 's{i}', 'B{i}', {10 + i});" for i in (3, 1, 7)))
            old.commit()
            old.close()
            db = Database(path)
            self.assertEqual(db.q("SELECT id, position FROM programs ORDER BY position, id"),
                             [{"id": 1, "position": 1}, {"id": 3, "position": 2}, {"id": 7, "position": 3}])
            db.x("UPDATE programs SET position=? WHERE id=?", (9, 1))
            db.x("INSERT INTO programs(id, slug, name, display) VALUES(8, 's8', 'B8', 18)")   # a row without one
            db.close()
            db = Database(path)        # second start: placed programs keep their place, the new one goes last
            self.assertEqual([(r["id"], r["position"]) for r in db.q("SELECT id, position FROM programs ORDER BY position, id")],
                             [(3, 2), (7, 3), (1, 9), (8, 10)])
            db.close()

    def test_fresh_database_has_the_column(self):
        db = Database(":memory:")
        self.assertIn("position", {r["name"] for r in db.q("PRAGMA table_info(programs)")})
        db.close()


class OrderApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        self.call = self.h.call

    async def asyncTearDown(self):
        await self.h.close()

    async def ids(self, path="/api/programs"):
        return [b["id"] for b in (await self.call("GET", path))["programs"]]

    async def test_new_programs_go_last_and_every_list_uses_the_order(self):
        a, b, c = [await self.h.make_program(n) for n in ("Alpha", "Beta", "Gamma")]
        self.assertEqual([x["position"] for x in (a, b, c)], [1, 2, 3])
        self.assertEqual(await self.ids(), [a["id"], b["id"], c["id"]])

        sub = self.h.ctx.events.subscribe()
        out = await self.call("PUT", "/api/programs/order", {"order": [c["id"], a["id"], b["id"]]})
        self.assertEqual([x["id"] for x in out["programs"]], [c["id"], a["id"], b["id"]])
        self.assertEqual([x["position"] for x in out["programs"]], [1, 2, 3])
        self.assertEqual(await self.ids(), [c["id"], a["id"], b["id"]])
        self.assertEqual(await self.ids("/api/state"), [c["id"], a["id"], b["id"]])
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        reordered = [f for f in frames if f.startswith(b"event: programs.reordered\n")]
        self.assertEqual(len(reordered), 1)
        data = json.loads(reordered[0].split(b"data: ", 1)[1])
        self.assertEqual(data, {"order": [c["id"], a["id"], b["id"]]})

        # A new program goes last; a delete leaves a gap that changes nothing.
        d = await self.h.make_program("Delta")
        self.assertEqual(await self.ids(), [c["id"], a["id"], b["id"], d["id"]])
        await self.call("DELETE", f"/api/programs/{a['id']}")
        self.assertEqual(await self.ids(), [c["id"], b["id"], d["id"]])
        e = await self.h.make_program("Echo")
        self.assertEqual(await self.ids(), [c["id"], b["id"], d["id"], e["id"]])

        entries = [x for x in (await self.call("GET", "/api/audit"))["entries"] if x["action"] == "program.reorder"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(json.loads(entries[0]["detail"]), {"order": ["gamma", "alpha", "beta"]})

    async def test_same_order_is_not_audited_or_published(self):
        a, b = await self.h.make_program("Alpha"), await self.h.make_program("Beta")
        sub = self.h.ctx.events.subscribe()
        await self.call("PUT", "/api/programs/order", {"order": [a["id"], b["id"]]})
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        self.assertFalse(any(f.startswith(b"event: programs.reordered\n") for f in frames))
        actions = [x["action"] for x in (await self.call("GET", "/api/audit"))["entries"]]
        self.assertNotIn("program.reorder", actions)

    async def test_validation_and_nothing_changes_on_error(self):
        a, b, c = [await self.h.make_program(n) for n in ("Alpha", "Beta", "Gamma")]
        before = await self.ids()
        for body in ({}, {"order": None}, {"order": "1,2,3"}, {"order": [a["id"], b["id"], str(c["id"])]},
                     {"order": [a["id"], b["id"], True]}, {"order": [a["id"], b["id"], 1.5]},
                     {"order": [a["id"], a["id"], b["id"], c["id"]]}, {"order": list(range(1000))}):
            await self.call("PUT", "/api/programs/order", body, expect=400)
        # Not the current set of programs: missing, extra or unknown ids.
        for order in ([a["id"], b["id"]], [a["id"], b["id"], c["id"], 999], [a["id"], b["id"], 999], []):
            out = await self.call("PUT", "/api/programs/order", {"order": order}, expect=409)
            self.assertIn("changed", out["error"])
        await self.call("PUT", "/api/programs/order", {"order": [c["id"], b["id"], a["id"]]}, headers={}, expect=403)
        self.assertEqual(await self.ids(), before)
        self.assertEqual([r["position"] for r in self.h.ctx.db.q("SELECT position FROM programs ORDER BY id")], [1, 2, 3])

    async def test_empty_grid_accepts_the_empty_order(self):
        self.assertEqual(await self.call("PUT", "/api/programs/order", {"order": []}), {"programs": []})

    async def test_gaps_are_renumbered(self):
        a, b = await self.h.make_program("Alpha"), await self.h.make_program("Beta")
        self.h.ctx.db.x("UPDATE programs SET position=40 WHERE id=?", (b["id"],))
        out = await self.call("PUT", "/api/programs/order", {"order": [b["id"], a["id"]]})
        self.assertEqual([(x["id"], x["position"]) for x in out["programs"]], [(b["id"], 1), (a["id"], 2)])


if __name__ == "__main__":
    unittest.main()
