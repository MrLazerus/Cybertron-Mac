"""The web client without a login (CYBERTRON_AUTH=none, the default) - web/js/api.js behaviour
under Node plus static checks of the pages that used to deal with the login.

Behaviour part: runs the real ES module with a fake fetch, a fake localStorage that counts every
access and a fake window.location; skipped when Node is missing.
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER
from test_web_messages import _node

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const load = (name, tag) => import(pathToFileURL(`${web}/js/${name}`).href + `?${tag}`);

const calls = [];
let respond = () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
globalThis.window = globalThis;
const store = new Map();
let storageTouched = 0;
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
  getItem: (k) => { storageTouched += 1; return store.has(k) ? store.get(k) : null; },
  setItem: (k, v) => { storageTouched += 1; store.set(k, String(v)); },
  removeItem: (k) => { storageTouched += 1; store.delete(k); },
} });
const redirects = [];
Object.defineProperty(globalThis, 'location', { configurable: true, value: { hash: '#/program/3/chat', host: 'localhost:7717', replace: (u) => redirects.push(u) } });
globalThis.fetch = async (url, init = {}) => {
  const call = { url: String(url), method: init.method || 'GET', headers: { ...(init.headers || {}) }, body: init.body };
  calls.push(call);
  return respond(call);
};
URL.createObjectURL = (blob) => `blob:test/${blob.size}`;

const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${detail}`; };
const KEY = 'X-Cybertron-Key';

// ============ no login ===========================================================================
{
  const api = await load('api.js', 'none');
  // a key left behind by an earlier password install must never be read or sent
  store.set('cybertron.session-key', JSON.stringify('OLD-KEY'));
  storageTouched = 0;
  respond = (call) => (call.url === '/api/auth' ? json({ setup_required: false, authenticated: true, auth: 'none' }) : json({ ok: true }));

  check('mode_unknown_before_asking', api.authMode() === null);
  const auth = await api.fetchAuth();
  check('fetch_auth_reply', auth.auth === 'none' && auth.authenticated === true);
  check('fetch_auth_is_one_request', calls.length === 1 && calls[0].url === '/api/auth' && !(KEY in calls[0].headers));
  check('mode_is_none', api.authMode() === 'none');

  await api.api.get('/api/state');
  await api.api.post('/api/kill', { on: true });
  check('no_key_header_on_any_request', calls.every((c) => !(KEY in c.headers)));
  check('csrf_header_still_sent', calls.at(-1).headers['X-Cybertron'] === '1' && !('X-Cybertron' in calls.at(-2).headers));
  check('session_key_is_null', api.sessionKey() === null && Object.keys(api.authHeaders()).length === 0);

  const before = calls.length;
  check('ticket_url_unchanged_no_request', await api.ticketUrl('/api/programs/3/vnc') === '/api/programs/3/vnc' && calls.length === before);

  check('set_key_is_a_noop', api.setSessionKey('NEW-KEY') === true && api.sessionKey() === null);
  api.clearSessionKey();
  check('old_key_left_alone', store.get('cybertron.session-key') === JSON.stringify('OLD-KEY'));

  respond = () => new Response(new Blob([new Uint8Array(4)], { type: 'image/png' }), { status: 200 });
  await api.imageUrl('/api/programs/3/screenshot');
  check('image_without_key', !(KEY in calls.at(-1).headers));

  // a 401 cannot happen; if it does: an error for the caller, no redirect, no loop
  respond = () => json({ error: 'Not authenticated' }, 401);
  let err = null;
  try { await api.api.get('/api/state'); } catch (e) { err = e; }
  let err2 = null;
  try { await api.api.post('/api/kill', { on: false }); } catch (e) { err2 = e; }
  check('401_is_an_ordinary_error', err instanceof api.ApiError && err.status === 401 && err2 instanceof api.ApiError);
  api.handleUnauthorized();
  check('401_never_redirects', redirects.length === 0, JSON.stringify(redirects));

  check('storage_never_touched', storageTouched === 0, String(storageTouched));
}

// ============ password login (opt-in) =============================================================
{
  calls.length = 0;
  redirects.length = 0;
  const api = await load('api.js', 'password');
  respond = (call) => (call.url === '/api/auth'
    ? json({ setup_required: false, authenticated: call.headers[KEY] === 'OLD-KEY', auth: 'password' })
    : json({ ok: true }));
  const auth = await api.fetchAuth();
  check('password_mode_detected', api.authMode() === 'password');
  check('password_auth_is_retried_with_the_key', calls.length === 2 && !(KEY in calls[0].headers)
    && calls[1].headers[KEY] === 'OLD-KEY' && auth.authenticated === true, JSON.stringify(calls));
  await api.api.get('/api/state');
  check('password_mode_sends_key', calls.at(-1).headers[KEY] === 'OLD-KEY');
  respond = () => json({ error: 'Not authenticated' }, 401);
  try { await api.api.get('/api/state'); } catch { /* expected */ }
  check('password_mode_401_goes_to_login', redirects.length === 1 && redirects[0] === '/login.html#/program/3/chat', JSON.stringify(redirects));

  // a server from before the "auth" field always had a login
  const old = await load('api.js', 'old');
  store.clear();
  respond = () => json({ setup_required: true, authenticated: false });
  await old.fetchAuth();
  check('old_server_means_password', old.authMode() === 'password');
}

console.log(JSON.stringify(results));
process.exit(0);
"""


def read(rel: str) -> str:
    return (WEB / rel).read_text(encoding="utf-8")


def strip_js_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", src)


class NoLoginClientBehaviour(unittest.TestCase):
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

    def test_mode_comes_from_api_auth(self):
        self._ok("mode_unknown_before_asking", "fetch_auth_reply", "fetch_auth_is_one_request", "mode_is_none")

    def test_no_key_no_ticket_no_storage(self):
        self._ok("no_key_header_on_any_request", "csrf_header_still_sent", "session_key_is_null",
                 "ticket_url_unchanged_no_request", "set_key_is_a_noop", "old_key_left_alone", "image_without_key",
                 "storage_never_touched")

    def test_a_401_never_redirects(self):
        self._ok("401_is_an_ordinary_error", "401_never_redirects")

    def test_password_mode_is_unchanged(self):
        self._ok("password_mode_detected", "password_auth_is_retried_with_the_key", "password_mode_sends_key",
                 "password_mode_401_goes_to_login", "old_server_means_password")

    def test_every_check_passed(self):
        self.assertEqual({k: v for k, v in self.results.items() if v is not True}, {})


class NoLoginStaticTests(unittest.TestCase):
    def test_app_boot_enters_without_a_login_and_never_redirects(self):
        app = strip_js_comments(read("js/app.js"))
        boot = app[app.index("async function boot()"):app.index("function init()")]
        self.assertIn("auth = await fetchAuth();", boot)
        self.assertIn("const open = Boolean(auth) && auth.auth === 'none';", boot)
        self.assertIn("if (!open && (!auth || auth.setup_required || !auth.authenticated)) {", boot)
        self.assertEqual(app.count("login.html"), 1)                 # only behind "!open"
        self.assertIn("if (err && err.status === 401 && !open) return;", boot)
        # the event stream: a toast, not a trip to the login page
        stream = app[app.index("function startStream()"):app.index("async function boot()")]
        self.assertIn("if (authMode() === 'none') {", stream)
        self.assertIn("toast(", stream)

    def test_login_page_leaves_when_there_is_no_login(self):
        login = strip_js_comments(read("js/login.js"))
        self.assertIn("const auth = await fetchAuth(quiet);", login)
        self.assertLess(login.index("if (auth.auth === 'none') enter();"), login.index("show('setup')"))
        self.assertTrue((WEB / "login.html").is_file())               # kept for password mode

    def test_login_page_served_for_root_reloads_instead_of_a_fragment_change(self):
        # Password mode serves the login page for "/" itself. With a deep link ("/#/grid") a
        # location.replace('/#/grid') is a same-document navigation: the form would stay.
        login = strip_js_comments(read("js/login.js"))
        enter = login[login.index("function enter() {"):login.index("function show(which)")]
        self.assertIn("if (window.location.pathname === '/') {", enter)
        self.assertLess(enter.index("window.location.reload();"), enter.index("window.location.replace("))

    def test_settings_hide_account_controls_and_show_the_access_line(self):
        settings = strip_js_comments(read("js/views/settings.js"))
        tab = settings[settings.index("function accountTab(container) {"):settings.index("const TABS = [")]
        guard = tab.index("if (state.auth === 'none') {")
        early_return = tab.index("return { destroy };", guard)      # destroy stops the Grid resources poll
        for needle in ("'Change password'", "'/api/password'", "'/api/logout'", "'Log out'", "clearSessionKey()"):
            self.assertGreater(tab.index(needle), early_return, needle)      # all of it is after the early return
        self.assertIn("aboutCard(parts)", tab[guard:early_return])
        self.assertIn("return `Access: no login — reachable from ${from}`;", settings)
        self.assertIn("text: accessLine()", settings)
        self.assertIn("state.auth === 'none' ? 'About' : 'Account'", settings)

    def test_store_takes_the_access_summary_from_state(self):
        store = strip_js_comments(read("js/store.js"))
        for needle in ("state.auth = snap.auth === 'none' || snap.auth === 'password' ? snap.auth : '';",
                       "state.bind = ", "state.allowFrom = Array.isArray(snap.allow_from)"):
            self.assertIn(needle, store)

    def test_session_key_storage_is_only_used_with_a_password(self):
        api = strip_js_comments(read("js/api.js"))
        body = api[api.index("export function sessionKey() {"):api.index("export function setSessionKey")]
        self.assertLess(body.index("if (mode !== 'password') return null;"), body.index("storage.get("))


if __name__ == "__main__":
    unittest.main()
