"""Behaviour tests for the session key in the web client (web/js/api.js, events.js, messages.js).

Runs the real ES modules under Node (>= 22) with a fake fetch and a fake localStorage; skipped
when Node is missing. Nothing here is needed on the VM.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER
from test_web_messages import _node

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);

const calls = [];                 // every fetch: {url, method, headers, body}
let respond = () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
globalThis.window = globalThis;
const store = new Map();
let storageWorks = true;
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
  getItem: (k) => { if (!storageWorks) throw new Error('blocked'); return store.has(k) ? store.get(k) : null; },
  setItem: (k, v) => { if (!storageWorks) throw new Error('blocked'); store.set(k, String(v)); },
  removeItem: (k) => { if (!storageWorks) throw new Error('blocked'); store.delete(k); },
} });
globalThis.fetch = async (url, init = {}) => {
  const call = { url: String(url), method: init.method || 'GET', headers: { ...(init.headers || {}) }, body: init.body };
  calls.push(call);
  return respond(call);
};
const revoked = [];
URL.createObjectURL = (blob) => `blob:test/${blob.size}`;
URL.revokeObjectURL = (u) => revoked.push(u);

const api = await mod('api.js');
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${detail}`; };
let unauthorized = 0;
api.onUnauthorized(() => { unauthorized += 1; });
api.setAuthMode('password');     // this file is about the opt-in password login (see test_web_auth_none.py)

// --- no key: nothing changes ---------------------------------------------------------------
await api.api.get('/api/state');
check('no_key_no_header', !('X-Cybertron-Key' in calls.at(-1).headers));
check('no_key_ticket_url_is_unchanged', await api.ticketUrl('/api/programs/3/vnc') === '/api/programs/3/vnc' && calls.length === 1);

// --- a key from the login reply goes into every request ------------------------------------
check('set_key_persists', api.setSessionKey('KEY-1') === true && api.sessionKey() === 'KEY-1');
check('server_without_key_is_fine', api.setSessionKey(undefined) === true && api.sessionKey() === 'KEY-1');
await api.api.get('/api/state');
check('get_carries_key', calls.at(-1).headers['X-Cybertron-Key'] === 'KEY-1' && !('X-Cybertron' in calls.at(-1).headers));
await api.api.post('/api/kill', { on: true });
check('post_carries_key_and_csrf', calls.at(-1).headers['X-Cybertron-Key'] === 'KEY-1' && calls.at(-1).headers['X-Cybertron'] === '1');
check('key_is_not_in_any_url', calls.every((c) => !c.url.includes('KEY-1')));

// --- another tab signs in: the new key is picked up without a reload -------------------------
store.set('cybertron.session-key', JSON.stringify('KEY-2'));
await api.api.get('/api/state');
check('key_is_read_per_request', calls.at(-1).headers['X-Cybertron-Key'] === 'KEY-2');

// --- tickets --------------------------------------------------------------------------------
respond = (call) => (call.url === '/api/ticket' ? json({ ticket: 'T 1/+', expires_in: 30, param: 'ticket' }) : json({}));
const vnc = await api.ticketUrl('/api/programs/3/vnc');
check('ticket_request', calls.at(-1).url === '/api/ticket' && calls.at(-1).method === 'POST'
  && JSON.parse(calls.at(-1).body).path === '/api/programs/3/vnc' && calls.at(-1).headers['X-Cybertron-Key'] === 'KEY-2');
check('ticket_appended', vnc === '/api/programs/3/vnc?ticket=T%201%2F%2B', vnc);
const file = await api.ticketUrl('/api/programs/3/file?path=%2Fhome%2Fa%20b.txt');
check('ticket_path_has_no_query', JSON.parse(calls.at(-1).body).path === '/api/programs/3/file');
check('ticket_joins_existing_query', file === '/api/programs/3/file?path=%2Fhome%2Fa%20b.txt&ticket=T%201%2F%2B', file);
const before = calls.length;
await api.ticketUrl('/api/programs/3/vnc');
check('ticket_is_fetched_fresh_each_time', calls.length === before + 1);
respond = () => json({ error: 'nope' }, 500);
let threw = false;
try { await api.ticketUrl('/api/programs/3/vnc'); } catch (err) { threw = err instanceof api.ApiError; }
check('ticket_failure_rejects', threw);

// --- images are fetched with the key and shown as blob: URLs --------------------------------
respond = () => new Response(new Blob([new Uint8Array(10)], { type: 'image/png' }), { status: 200 });
const src = await api.imageUrl('/api/programs/3/screenshot?t=1');
check('image_is_a_blob_url', src === 'blob:test/10', src);
check('image_request_carries_key', calls.at(-1).headers['X-Cybertron-Key'] === 'KEY-2' && calls.at(-1).url === '/api/programs/3/screenshot?t=1');
respond = () => new Response('<html>', { status: 200, headers: { 'Content-Type': 'text/html' } });
threw = false;
try { await api.imageUrl('/api/programs/3/screenshot'); } catch { threw = true; }
check('non_image_is_refused', threw);
respond = () => json({ error: 'gone' }, 503);
threw = false;
try { await api.imageUrl('/api/programs/3/screenshot'); } catch (err) { threw = err.status === 503; }
check('image_error_rejects', threw);

// --- SSE carries the key ------------------------------------------------------------------------
{
  globalThis.document = { addEventListener() {}, removeEventListener() {}, visibilityState: 'visible' };
  window.addEventListener = () => {};
  window.removeEventListener = () => {};
  const { EventStream } = await mod('events.js');
  let sseUnauthorized = 0;
  respond = () => json({ error: 'Not authenticated' }, 401);
  const stream = new EventStream('/api/events', { onUnauthorized: () => { sseUnauthorized += 1; } });
  stream.start();
  await new Promise((r) => setTimeout(r, 20));
  check('sse_carries_key', calls.at(-1).url === '/api/events' && calls.at(-1).headers['X-Cybertron-Key'] === 'KEY-2'
    && calls.at(-1).headers.Accept === 'text/event-stream');
  check('sse_401_reports_unauthorized', sseUnauthorized === 1);
  stream.stop();
}

// --- 401: forget the key that was sent, but not a newer one -----------------------------------
respond = () => json({ error: 'Not authenticated' }, 401);
try { await api.api.get('/api/state'); } catch { /* expected */ }
check('401_forgets_the_key', api.sessionKey() === null && unauthorized === 1, String(api.sessionKey()));
api.setSessionKey('KEY-3');
respond = () => { store.set('cybertron.session-key', JSON.stringify('KEY-4')); return json({ error: 'Not authenticated' }, 401); };
try { await api.api.get('/api/state'); } catch { /* expected */ }
check('401_keeps_a_key_another_tab_just_stored', api.sessionKey() === 'KEY-4', String(api.sessionKey()));
respond = () => json({ error: 'Not authenticated' }, 401);
try { await api.api.get('/api/auth', { quiet401: true }); } catch { /* expected */ }
check('quiet_401_keeps_the_key', api.sessionKey() === 'KEY-4');

// --- logout ---------------------------------------------------------------------------------
api.clearSessionKey();
check('clear_removes_key', api.sessionKey() === null && !store.has('cybertron.session-key'));

// --- storage blocked: the caller is told the key will not survive the page change ------------
storageWorks = false;
check('blocked_storage_is_reported', api.setSessionKey('KEY-5') === false);
check('blocked_storage_still_works_in_this_page', api.sessionKey() === 'KEY-5');
api.clearSessionKey();
storageWorks = true;

// --- message.deleted removes the bubble from the cache ----------------------------------------
{
  const st = await mod('store.js');
  const { timeline, loadLatest } = await mod('messages.js');
  const msg = (id, extra = {}) => ({ id, program_id: 1, run_id: 1, role: 'assistant', kind: 'text', content: 'x', reasoning: '', streaming: false, ...extra });
  const changes = [];
  st.on('timeline', (change) => changes.push(change));
  respond = () => json({ messages: [msg(5), msg(6, { streaming: true, content: '' })], has_more: false });
  const cache = timeline(1);
  await loadLatest(1);
  st.applyEvent('message.deleted', { program_id: 1, message_id: 6 });
  check('deleted_message_leaves_the_cache', !cache.byId.has(6) && cache.list.map((m) => m.id).join() === '5');
  check('deleted_message_emits_remove', changes.some((c) => c.type === 'remove' && c.messageId === 6 && c.programId === 1));
  const count = changes.length;
  st.applyEvent('message.deleted', { program_id: 1, message_id: 99 });
  st.applyEvent('message.deleted', { program_id: 2, message_id: 5 });
  check('unknown_delete_is_ignored', changes.length === count && cache.byId.has(5));
  // A late delta for the deleted message must not resurrect or refetch it.
  const fetches = calls.length;
  st.applyEvent('message.delta', { program_id: 1, message_id: 6, field: 'content', text: 'x' });
  await new Promise((r) => setTimeout(r, 30));
  check('late_delta_for_deleted_message_is_dropped', !cache.byId.has(6) && calls.length === fetches);
}

console.log(JSON.stringify(results));
process.exit(0);
"""


class SessionKeyClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if not node:
            raise unittest.SkipTest("needs Node >= 22 on the dev machine")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS,
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f"harness crashed:\n{proc.stdout[-3000:]}\n{proc.stderr[-3000:]}")
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def _ok(self, *names):
        for name in names:
            self.assertIn(name, self.results)
            self.assertIs(self.results[name], True, f"{name}: {self.results[name]}")

    def test_cookie_only_sessions_are_unchanged(self):
        self._ok("no_key_no_header", "no_key_ticket_url_is_unchanged")

    def test_key_goes_into_every_request_and_never_into_a_url(self):
        self._ok("set_key_persists", "server_without_key_is_fine", "get_carries_key", "post_carries_key_and_csrf",
                 "key_is_not_in_any_url", "key_is_read_per_request", "sse_carries_key", "sse_401_reports_unauthorized")

    def test_tickets_for_urls_without_headers(self):
        self._ok("ticket_request", "ticket_appended", "ticket_path_has_no_query", "ticket_joins_existing_query",
                 "ticket_is_fetched_fresh_each_time", "ticket_failure_rejects")

    def test_images_are_fetched_with_the_key(self):
        self._ok("image_is_a_blob_url", "image_request_carries_key", "non_image_is_refused", "image_error_rejects")

    def test_key_lifecycle(self):
        self._ok("401_forgets_the_key", "401_keeps_a_key_another_tab_just_stored", "quiet_401_keeps_the_key",
                 "clear_removes_key", "blocked_storage_is_reported", "blocked_storage_still_works_in_this_page")

    def test_message_deleted(self):
        self._ok("deleted_message_leaves_the_cache", "deleted_message_emits_remove", "unknown_delete_is_ignored",
                 "late_delta_for_deleted_message_is_dropped")

    def test_every_check_passed(self):
        failed = {k: v for k, v in self.results.items() if v is not True}
        self.assertEqual(failed, {})


if __name__ == "__main__":
    unittest.main()
