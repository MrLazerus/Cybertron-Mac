"""Behaviour tests for the chat timeline cache (web/js/messages.js).

The UI has no build step and no JS test runner, so these run the real ES module under Node when
a recent Node is on the dev machine (>= 22, which loads extension-less-config ES modules by
syntax detection) and are skipped otherwise. Nothing here is needed on the VM.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);

// --- fake server -------------------------------------------------------------------------
const waiting = [];           // fetches not yet answered: {url, resolve}
globalThis.window = globalThis;
globalThis.fetch = (url) => new Promise((resolve) => waiting.push({ url: String(url), resolve }));
function answer(messages, has_more = false) {
  const next = waiting.shift();
  if (!next) throw new Error('no request is waiting');
  next.resolve(new Response(JSON.stringify({ messages, has_more }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
}
const tick = () => new Promise((r) => setTimeout(r, 0));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const store = await mod('store.js');
const { timeline, loadLatest, stitch, dropTimeline } = await mod('messages.js');
const msg = (id, extra = {}) => ({ id, program_id: 1, run_id: 1, role: 'assistant', kind: 'text', content: '', reasoning: '', streaming: false, ...extra });
const results = {};
const events = [];
store.on('timeline', (change) => events.push(change.type));
function check(name, cond, detail = '') {
  results[name] = cond ? true : `FAILED ${detail}`;
}

// --- stitch ------------------------------------------------------------------------------
check('stitch_append', stitch('abc', 3, 'def') === 'abcdef');
check('stitch_from_empty', stitch('', 0, 'hi') === 'hi' && stitch(undefined, 0, 'hi') === 'hi');
check('stitch_gap', stitch('abc', 5, 'xyz') === null);
check('stitch_duplicate', stitch('abcdef', 3, 'def') === 'abcdef' && stitch('abcdef', 1, 'bc') === 'abcdef');
check('stitch_partial_overlap', stitch('abcd', 2, 'cdef') === 'abcdef');
check('stitch_mismatch_is_a_gap', stitch('abcd', 2, 'XYef') === null);
check('stitch_no_offset', stitch('abc', undefined, 'd') === null && stitch('abc', -1, 'd') === null);
// Offsets counted in code points (Python len) and in UTF-16 units (JS length) both work.
const rocket = 'go \u{1F680} ';            // 5 code points, 6 UTF-16 units
check('stitch_code_point_offset', stitch(rocket, 5, 'now') === `${rocket}now`);
check('stitch_utf16_offset', stitch(rocket, 6, 'now') === `${rocket}now`);
check('stitch_code_point_overlap', stitch(rocket, 3, '\u{1F680} now') === `${rocket}now`);

// --- events that arrive while the first page is in flight are replayed, not dropped -------
{
  const cache = timeline(1);
  const load = loadLatest(1);
  await tick();
  store.emit('message.created', { message: msg(11, { role: 'assistant', kind: 'question', content: 'Which account?' }) });
  store.emit('message.created', { message: msg(10, { content: 'old copy' }) });   // also in the page
  store.emit('message.updated', { message: msg(9, { kind: 'tool_call', tool: { status: 'ok' } }) });
  answer([msg(9, { kind: 'tool_call', tool: { status: 'running' } }), msg(10, { content: 'page copy' })]);
  await load;
  check('queued_created_is_kept', cache.byId.has(11) && cache.list.map((m) => m.id).join() === '9,10,11', cache.list.map((m) => m.id).join());
  check('queued_created_does_not_regress_page', cache.byId.get(10).content === 'page copy');
  check('queued_update_applies', cache.byId.get(9).tool.status === 'ok');
  check('loading_cleared', cache.loading === null && cache.pending.length === 0);
}

// --- a page loaded mid-stream: later deltas must not leave a hole -------------------------
{
  dropTimeline(1);
  const cache = timeline(1);
  let load = loadLatest(1);
  await tick();
  // The page was written 2 s ago: it has 'Hello' but the stream is already at 'Hello, wor'.
  answer([msg(20, { content: 'Hello' })]);
  await load;
  store.emit('message.delta', { program_id: 1, message_id: 20, field: 'content', text: 'ld', offset: 10 });
  check('gap_is_not_appended', cache.byId.get(20).content === 'Hello', cache.byId.get(20).content);
  check('gap_holds_the_chunk', cache.held.get(20)?.length === 1);
  store.emit('message.delta', { program_id: 1, message_id: 20, field: 'content', text: '!', offset: 12 });
  await sleep(260);                                    // the heal refetch fires
  check('gap_triggers_one_refetch', waiting.length === 1, String(waiting.length));
  // A delta that lands while the refetch is in flight is queued and replayed after it.
  store.emit('message.delta', { program_id: 1, message_id: 20, field: 'content', text: ' Bye', offset: 13 });
  answer([msg(20, { content: 'Hello, wor', streaming: true })]);
  await cache.loading;
  await tick();
  check('gap_healed', cache.byId.get(20).content === 'Hello, world! Bye', cache.byId.get(20).content);
  check('held_is_empty_after_heal', cache.held.size === 0 && cache.healTries === 0);
  check('healed_message_is_streaming', cache.byId.get(20).streaming === true);
  // In-order deltas keep appending; a repeated one is ignored.
  store.emit('message.delta', { program_id: 1, message_id: 20, field: 'content', text: '.', offset: 17 });
  store.emit('message.delta', { program_id: 1, message_id: 20, field: 'content', text: '.', offset: 17 });
  check('in_order_delta_appends_once', cache.byId.get(20).content === 'Hello, world! Bye.');
  // A reload whose page is behind the live text does not take text away.
  load = loadLatest(1, { force: true });
  await tick();
  answer([msg(20, { content: 'Hello, wor' })]);
  await load;
  check('stale_page_does_not_regress_stream', cache.byId.get(20).content === 'Hello, world! Bye.' && cache.byId.get(20).streaming === true, cache.byId.get(20).content);
  // The end of the stream replaces everything.
  store.emit('message.updated', { message: msg(20, { content: 'Hello, world! Bye. Done' }) });
  check('final_update_wins', cache.byId.get(20).content === 'Hello, world! Bye. Done' && cache.byId.get(20).streaming === false);
}

// --- deltas without an offset (older server) still append ---------------------------------
{
  const cache = timeline(1);
  store.emit('message.created', { message: msg(30, { streaming: true }) });
  store.emit('message.delta', { program_id: 1, message_id: 30, field: 'reasoning', text: 'hm' });
  store.emit('message.delta', { program_id: 1, message_id: 30, field: 'reasoning', text: 'm' });
  check('legacy_delta_appends', cache.byId.get(30).reasoning === 'hmm');
}

// --- resync: reload once more when a page was already in flight ---------------------------
{
  const cache = timeline(1);
  const first = loadLatest(1, { force: true });
  await tick();
  store.emit('resync');
  check('resync_marks_stale', cache.loaded === false && cache.again === true);
  store.emit('message.created', { message: msg(40, { role: 'user', content: 'from a routine' }) });
  answer([msg(20, { content: 'Hello, world! Bye. Done' }), msg(30, { reasoning: 'hmm', content: 'ok' })]);
  await first;
  await tick();
  check('resync_refetches_again', waiting.length === 1, String(waiting.length));
  check('created_during_resync_kept', cache.byId.has(40));
  answer([msg(20, { content: 'Hello, world! Bye. Done' }), msg(30, { reasoning: 'hmm', content: 'ok' }), msg(40, { role: 'user', content: 'from a routine' })]);
  await cache.loading;
  await tick();
  check('resync_settles', cache.loaded === true && cache.again === false && cache.list.map((m) => m.id).join() === '20,30,40', cache.list.map((m) => m.id).join());
}

// --- a hidden timeline (no load in flight) still ignores events until it is opened --------
{
  const cache = timeline(1);
  store.emit('resync');
  store.emit('message.created', { message: msg(50) });
  check('hidden_cache_drops_events', !cache.byId.has(50) && cache.pending.length === 0);
}

// --- a clean-up: nothing of what was loaded before may stay, also not of a page that is on its way ------
{
  dropTimeline(1);
  const cache = timeline(1);
  let load = loadLatest(1);
  await tick();
  answer([msg(60, { kind: 'tool_call', tool: { status: 'ok', result: 'long' } })]);
  await load;
  const other = timeline(2);
  other.loaded = true;
  events.length = 0;
  store.emit('storage', { programs: [1, 99] });
  check('cleanup_empties_the_cache', cache.list.length === 0 && cache.byId.size === 0 && cache.loaded === false && events.join() === 'stale', events.join());
  check('cleanup_leaves_others', other.loaded === true);
  load = loadLatest(1);
  await tick();
  store.emit('storage', { programs: [1] });
  answer([msg(60, { kind: 'tool_call', tool: { status: 'ok', result: 'long' } })]);
  await load;
  await tick();
  check('cleanup_loads_once_more', waiting.length === 1, String(waiting.length));
  answer([msg(60, { kind: 'tool_call', tool: { status: 'ok', result: 'l', trimmed: {} } })]);
  await cache.loading;
  await tick();
  cache.hasMore = true;
  const older = (await mod('messages.js')).loadOlder(1);
  await tick();
  store.emit('storage', { programs: [1] });
  answer([msg(5)]);
  check('cleanup_drops_an_older_page', (await older).length === 0 && cache.list.length === 0 && cache.loadingOlder === null);
  load = loadLatest(1);
  await tick();
  answer([msg(60, { kind: 'tool_call', tool: { status: 'ok', result: 'l', trimmed: {} } })]);
  await load;
  check('cleanup_settles', cache.loaded === true && cache.byId.get(60).tool.result === 'l');
}

console.log(JSON.stringify(results));
process.exit(0);
"""


def _node() -> str | None:
    exe = shutil.which("node")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
        major = int(out.lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return exe if major >= 22 else None


class TimelineCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if not node:
            raise unittest.SkipTest("needs Node >= 22 on the dev machine")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS,
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f"harness crashed:\n{proc.stdout}\n{proc.stderr}")
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def _ok(self, *names):
        for name in names:
            self.assertIn(name, self.results)
            self.assertIs(self.results[name], True, f"{name}: {self.results[name]}")

    def test_stitch_joins_by_offset(self):
        self._ok("stitch_append", "stitch_from_empty", "stitch_gap", "stitch_duplicate",
                 "stitch_partial_overlap", "stitch_mismatch_is_a_gap", "stitch_no_offset")

    def test_stitch_accepts_code_point_and_utf16_offsets(self):
        self._ok("stitch_code_point_offset", "stitch_utf16_offset", "stitch_code_point_overlap")

    def test_events_during_a_load_are_replayed(self):
        self._ok("queued_created_is_kept", "queued_created_does_not_regress_page", "queued_update_applies",
                 "loading_cleared")

    def test_mid_stream_load_has_no_hole(self):
        self._ok("gap_is_not_appended", "gap_holds_the_chunk", "gap_triggers_one_refetch", "gap_healed",
                 "held_is_empty_after_heal", "healed_message_is_streaming", "in_order_delta_appends_once",
                 "stale_page_does_not_regress_stream", "final_update_wins")

    def test_deltas_without_offset_still_append(self):
        self._ok("legacy_delta_appends")

    def test_resync_reloads_and_keeps_events(self):
        self._ok("resync_marks_stale", "resync_refetches_again", "created_during_resync_kept", "resync_settles",
                 "hidden_cache_drops_events")

    def test_cleanup_reloads(self):
        self._ok("cleanup_empties_the_cache", "cleanup_leaves_others", "cleanup_loads_once_more", "cleanup_drops_an_older_page", "cleanup_settles")

    def test_every_check_passed(self):
        failed = {k: v for k, v in self.results.items() if v is not True}
        self.assertEqual(failed, {})


if __name__ == "__main__":
    unittest.main()
