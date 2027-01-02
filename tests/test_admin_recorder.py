"""The flight recorder (SPEC section 13.1)."""

from __future__ import annotations

import json
import subprocess
import time
import unittest
from pathlib import Path

from node_support import NODE_FILTER
from test_foundation_support import Harness
from test_web_messages import _node

from cybertron import serialize
from cybertron.admin import prices, recorder


def fake_key(rest: str = "q7") -> str:
    return "s" + "k-" + rest * 15


class RecorderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(self.h.close)
        self.db = self.h.ctx.db
        self.rec = self.h.ctx.admin.recorder
        self.program = (await self.h.make_program())["id"]

    def run_row(self, status="done", program=None) -> int:
        return self.db.x("INSERT INTO runs(program_id, source, status, steps, started_at, ended_at, prompt_tokens, completion_tokens) "
                         "VALUES(?,'user',?,1,?,?,0,0)", (program or self.program, status, serialize.now_iso(), serialize.now_iso()))

    def fly(self, run_id: int, **tool) -> None:
        note = self.h.ctx.admin.note
        ids = {"run_id": run_id, "program_id": self.program}
        note("run_started", source="user", task=None, **ids)
        note("model_call", provider_id=1, provider="P", model="m", purpose="step", ms=1200, usage={"prompt_tokens": 1000, "completion_tokens": 100},
             status="ok", error="", estimate=900, content="I will write it.", tools=["file_write"], **ids)
        note("tool", **{"name": "file_write", "args": {"path": "a.txt", "content": "hello"}, "status": "ok", "result": "wrote", "ms": 3, "ran": True,
                        "message_id": 1, "rule": None, **ids, **tool})
        note("run_ended", outcome="done", error="", reason="", **ids)

    async def test_a_run_from_start_to_end(self):
        prices.write(self.db, {"1:m": {"in": 2, "out": 10}})
        run = self.run_row()
        self.fly(run)
        found = await self.h.call("GET", f"/api/admin/recorder/runs/{run}")
        self.assertEqual([e["kind"] for e in found["events"]], ["run_started", "model_call", "file", "run_ended"])
        call, file = found["events"][1:3]
        self.assertEqual((call["ms"], call["tokens_in"], call["tokens_out"]), (1200, 1000, 100))
        self.assertAlmostEqual(call["cost"], 0.003)
        self.assertEqual(file["detail"]["file"], {"path": "a.txt", "change": "written"})
        self.assertEqual((found["run"]["calls"], found["run"]["files"], found["run"]["problems"]), (1, 1, 0))
        self.assertFalse(found["run"]["cost_unknown"])
        listed = (await self.h.call("GET", "/api/admin/recorder/runs"))["runs"]
        self.assertEqual([r["id"] for r in listed], [run])

    async def test_an_unknown_price_is_said(self):
        run = self.run_row()
        self.fly(run)
        self.assertTrue((await self.h.call("GET", f"/api/admin/recorder/runs/{run}"))["run"]["cost_unknown"])

    async def test_tokens_are_estimated_when_the_server_does_not_say(self):
        self.assertEqual(recorder.tokens_of({"status": "ok", "usage": {}, "estimate": 50, "content": "x" * 35}), (50, 11, True))
        self.assertEqual(recorder.tokens_of({"status": "error", "usage": {}, "estimate": 50}), (0, 0, False))

    async def test_secrets_are_hidden_before_they_are_stored(self):
        await self.h.make_provider(api_key=fake_key("zz"))
        other = fake_key("a1")
        run = self.run_row()
        self.fly(run, name="shell_exec", args={"command": f"curl -H 'Authorization: Bearer {fake_key('zz')}' x; echo {other}", "password": "abcd"},
                 result=f"ok {other}")
        raw = json.dumps(self.db.q("SELECT * FROM admin_events"))
        for value in (fake_key("zz"), other, '"abcd'):
            self.assertNotIn(value, raw)
        self.assertIn("[hidden]", raw)

    async def test_an_encoded_secret_is_hidden_too(self):
        import base64
        key = fake_key("z9Q")
        await self.h.make_provider(api_key=key)
        for before, after in (("", "\n"), ("K=", ""), ("ab", "x"), ("", "")):
            for text in (base64.b64encode((before + key + after).encode()).decode(), (before + key).encode().hex()):
                hidden = self.h.ctx.admin.redactor.text("out: " + text)
                self.assertLess(len(hidden), 30, (before, after, hidden))

    async def test_the_signature_of_an_address_is_hidden(self):
        hide = self.h.ctx.admin.redactor.text
        for name in ("sig", "signature", "X-Amz-Signature", "X-Goog-Signature"):
            self.assertEqual(hide("get https://example.com/f?a=1&%s=abc%%2Fdef%%3D&b=2 now" % name),
                             "get https://example.com/f?a=1&%s=[hidden]&b=2 now" % name)
        self.assertEqual(hide(r'"https://example.com/f?a=1\u0026X-Amz-Signature=abcdef\u0026b=2"'),
                         r'"https://example.com/f?a=1\u0026X-Amz-Signature=[hidden]\u0026b=2"')
        self.assertNotIn("abcdef", hide("https://example.com/go?to=https%3A%2F%2Fx.example%2Ff%3Fsig%3Dabcdef%26b%3D2"))
        for text in ("https://example.com/f?design=abcdef&signal=abcdef", "sig=abcdef", "the signature = mine"):
            self.assertEqual(hide(text), text)

    async def test_half_a_secret_is_not_kept_either(self):
        key = fake_key("b2")
        for length in range(1480, 1502, 3):
            run = self.run_row()
            self.fly(run, args={"path": "x" * (length % 240) + " " + key}, result="x" * length + " " + key, status="error")
        self.assertNotIn(key[:8], json.dumps(self.db.q("SELECT * FROM admin_events")))

    async def test_long_texts_do_not_stall_the_server(self):
        began = time.monotonic()
        for text in ("x" * 3_000_000, "a." * 1_000_000, "eyJaaaaaaaaa-" * 200_000, "token" * 400_000, "-----BEGIN " * 200_000, "token=" + " " * 900_000):
            self.h.ctx.admin.redactor.text(text)
        self.assertLess(time.monotonic() - began, 10)

    async def test_reading_changes_nothing(self):
        """A replay is a walk over stored rows: no route of the recorder starts or repeats anything."""
        run = self.run_row()
        self.fly(run)
        before = (self.h.runtime.calls[:], list(self.h.ctx.programd.backend.calls), self.db.q("SELECT * FROM admin_events"))
        for path in (f"runs/{run}", "runs?text=hello", "runs?outcome=problems", "changes", "settings", "prices"):
            await self.h.call("GET", "/api/admin/recorder/" + path)
        self.assertEqual(before, (self.h.runtime.calls, self.h.ctx.programd.backend.calls, self.db.q("SELECT * FROM admin_events")))

    async def test_filters(self):
        good, bad = self.run_row(), self.run_row()
        self.fly(good)
        self.fly(bad, status="error", args={"path": "needle.txt"})
        get = lambda q: self.h.call("GET", "/api/admin/recorder/runs?" + q)         # noqa: E731
        self.assertEqual([r["id"] for r in (await get("outcome=problems"))["runs"]], [bad])
        self.assertEqual([r["id"] for r in (await get("text=NEEDLE"))["runs"]], [bad])
        self.assertEqual([r["id"] for r in (await get(f"before={bad}"))["runs"]], [good])
        self.assertEqual((await get("program=999"))["runs"], [])
        page = await get("limit=1")
        self.assertEqual((len(page["runs"]), page["more"]), (1, True))

    async def test_the_totals_stay_right(self):
        self.rec.prune()
        for n in range(30):
            self.rec.note("question", run_id=None, program_id=None, text="q%d" % n)
        self.db.x("UPDATE admin_events SET at='2001-01-01T00:00:00.000Z' WHERE id IN (SELECT id FROM admin_events ORDER BY id LIMIT 7)")
        self.rec.prune()
        use = self.rec.usage()
        self.assertEqual(self.rec._totals, [use["events"], use["bytes"]])

    async def test_events_of_a_program_an_older_version_has_deleted(self):
        self.db.x("INSERT INTO admin_events(at, kind, program_id, size) VALUES(?, 'tool', 9999, 5)", (serialize.now_iso(),))
        self.db.x("INSERT INTO admin_events(at, kind, program_id, size) VALUES(?, 'change', 9999, 5)", (serialize.now_iso(),))
        await self.rec.start()
        rows = self.db.q("SELECT kind, program_id FROM admin_events WHERE size=5")
        self.assertEqual(rows, [{"kind": "change", "program_id": None}])

    async def test_storage_stays_bounded(self):
        self.db.set_setting("admin_recorder", json.dumps({"on": True, "days": 30, "max_mb": 10}))
        self.rec._settings = None
        for n in range(3000):
            self.db.x("INSERT INTO admin_events(at, kind, size) VALUES(?, 'tool', 5000)", (serialize.now_iso(),))
        self.db.x("UPDATE admin_events SET at='2001-01-01T00:00:00.000Z' WHERE id<=10")
        self.rec._totals = None                 # these did not go through the recorder
        self.rec.prune()
        use = self.rec.usage()
        self.assertLessEqual(use["bytes"], 10 * 1024 * 1024)
        self.assertGreater(use["events"], 1000)
        self.assertEqual(self.db.one("SELECT MIN(id) AS n FROM admin_events WHERE id<=10")["n"], None)
        self.assertEqual(self.db.one("SELECT MAX(id) AS n FROM admin_events")["n"], self.db.one("SELECT seq AS n FROM sqlite_sequence WHERE name='admin_events'")["n"])

    async def test_a_huge_event_is_cut(self):
        run = self.run_row()
        self.fly(run, args={"path": "a", "content": "x" * 3_000_000}, result="y" * 3_000_000)
        self.assertLess(self.db.one("SELECT MAX(size) AS n FROM admin_events")["n"], 8000)

    async def test_off_records_nothing_but_the_switch(self):
        await self.h.call("PUT", "/api/admin/recorder/settings", {"on": False})
        count = self.rec.usage()["events"]
        self.fly(self.run_row())
        self.assertEqual(self.rec.usage()["events"], count)
        last = self.db.one("SELECT * FROM admin_events ORDER BY id DESC LIMIT 1")
        self.assertIn("recorder.settings", last["detail"])

    async def test_nothing_is_written_during_an_upgrade(self):
        count = self.rec.usage()["events"]
        self.h.ctx.updates.frozen = lambda: True
        self.fly(self.run_row())
        self.assertEqual(self.rec.usage()["events"], count)

    async def test_bad_settings(self):
        for body in ({"days": 0}, {"days": 9999}, {"max_mb": 1}, {"on": "yes"}):
            await self.h.call("PUT", "/api/admin/recorder/settings", body, expect=400)
        for body in ({"prices": 3}, {"prices": [{"provider_id": 1, "model": "m", "price": {"in": -1, "out": 1}}]},
                     {"prices": [{"provider_id": 1, "model": "", "price": None}]}):
            await self.h.call("PUT", "/api/admin/recorder/prices", body, expect=400)

    async def test_a_run_cut_off_by_a_restart_gets_an_end(self):
        run = self.run_row("interrupted")
        self.h.ctx.admin.note("run_started", run_id=run, program_id=self.program, source="user", task=None)
        await self.rec.start()
        self.assertEqual(self.rec.facts(run)[-1]["status"], "interrupted")

    async def test_changes_and_their_category(self):
        self.h.ctx.audit.log("user", "provider.update", {"id": 1})
        self.h.ctx.audit.log("user", "grid.kill_on")
        self.h.ctx.audit.log("program:x", "tool.shell_exec", {"args": {}})
        rows = (await self.h.call("GET", "/api/admin/recorder/changes"))["events"]
        self.assertEqual([(r["title"], r["category"]) for r in rows[:2]], [("grid.kill_on", "security"), ("provider.update", "admin")])

    async def test_a_long_change_keeps_its_details_and_hides_secrets(self):
        key = fake_key("c3")
        self.h.ctx.audit.log("user", "provider.update", {"id": 5, "notes": ["x" * 100] * 39 + ["y" * 20 + " " + key]})
        row = (await self.h.call("GET", "/api/admin/recorder/changes"))["events"][0]
        self.assertEqual(row["detail"]["id"], 5)
        self.assertNotIn(key[:8], json.dumps(row))

    async def test_a_deleted_program_takes_its_runs_along(self):
        self.fly(self.run_row())
        self.h.ctx.admin.program_deleted(self.program, "scout")
        self.assertEqual(self.db.q("SELECT * FROM admin_events WHERE run_id IS NOT NULL"), [])
        self.assertTrue(self.db.q("SELECT * FROM admin_events WHERE kind='change'"))

    async def test_a_chain_shows_all_its_programs(self):
        second = (await self.h.make_program("Second"))["id"]
        one, two = self.run_row(), self.run_row(program=second)
        self.fly(one)
        self.fly(two, program_id=second)
        for run, program in ((one, self.program), (two, second)):
            self.db.x("INSERT INTO team_runs(run_id, kind, chain_id, program_id) VALUES(?, 'wake', 7, ?)", (run, program))
        found = await self.h.call("GET", "/api/admin/recorder/chains/7")
        self.assertEqual([r["id"] for r in found["runs"]], [one, two])
        self.assertEqual(len(found["events"]), 8)
        self.assertEqual((await self.h.call("GET", f"/api/admin/recorder/runs/{one}"))["run"]["chain_id"], 7)
        await self.h.call("GET", "/api/admin/recorder/chains/8", expect=404)

    async def test_clear(self):
        self.fly(self.run_row())
        await self.h.call("POST", "/api/admin/recorder/clear", {})
        self.assertEqual((await self.h.call("GET", "/api/admin/recorder/runs"))["runs"], [])


MODEL = r"""
import { pathToFileURL } from 'node:url';
const m = await import(pathToFileURL(`${process.argv[2]}/js/admin/recorder-model.js`).href);
const out = {};
const is = (name, got, want) => { out[name] = JSON.stringify(got) === JSON.stringify(want) ? true : { got, want }; };
is('ms', [5, 4200, 59999, 185000, 7440000].map(m.duration), ['5 ms', '4.2 s', '1 min 0 s', '3 min 5 s', '2 h 4 min']);
is('money', [m.money(0), m.money(0.001), m.money(1.5), m.money(0, true), m.money(2, true)],
  ['$0', 'under $0.01', '$1.50', 'cost not known', 'more than $2.00']);
const at = (s) => `2027-01-01T00:00:${s}.000Z`;
const ev = [{ id: 1, at: at('00'), kind: 'tool', status: 'ok' }, { id: 2, at: at('08'), kind: 'file', status: 'error' }, { id: 3, at: at('50'), kind: 'answer', status: '' }];
is('kinds', m.filterEvents(ev, 'question', false).map((e) => e.id), [3]);
is('problems', m.filterEvents(ev, '', true).map((e) => e.id), [2]);
is('merged', m.merged(ev.slice(0, 2), ev).map((e) => e.id), [1, 2, 3]);
is('delay', [m.replayDelay(ev[0], ev[1], '16'), m.replayDelay(ev[1], ev[2], '1'), m.replayDelay(ev[1], ev[0], '1')], [500, 2000, 120]);
is('unknown_price', m.eventFacts({ kind: 'model_call', status: 'ok', cost: null, ms: 10, detail: {} }), ['10 ms', 'cost not known']);
is('shell_says_it', m.detailRows({ kind: 'tool', detail: { args: { command: 'x' }, may_change_files: true } }).length, 2);
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(_node(), "needs Node 22 or newer")
class PageModelTests(unittest.TestCase):
    def test_wording_filters_and_replay_clock(self):
        web = Path(__file__).resolve().parent.parent / "web"
        done = subprocess.run([_node(), *NODE_FILTER, "--input-type=module", "-", str(web)], input=MODEL, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        for name, result in json.loads(done.stdout).items():
            with self.subTest(name):
                self.assertIs(result, True, result)
