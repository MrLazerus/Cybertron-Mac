"""Settings > Updates (SPEC section 12): web/js/update-texts.js and web/js/views/updates.js.

Behaviour part: both modules run under Node >= 22 (skipped otherwise), the view with a minimal fake DOM, a fake
server and timers that the test fires itself. Static part: the tab, its place, and what the page must not do.
How it looks, the layout and the focus need a real browser; tests/play_upgrade.py is the server for that.
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

from test_web_messages import _node
from test_web_static import strip_js_comments

WEB = Path(__file__).resolve().parent.parent / "web"

TEXTS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const m = await import(pathToFileURL(`${web}/js/update-texts.js`).href);
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${JSON.stringify(detail)}`; };
const at = (state, more = {}) => ({ state, tag: 'v0.3.0', from_version: '0.2.0', installed: '0.2.0', ...more });

check('plain_version', m.plainVersion('v1.2.3') === '1.2.3' && m.plainVersion(undefined) === '');
check('day_is_utc', m.day('2027-01-20T00:00:00Z') === 'Jan 20, 2027', m.day('2027-01-20T00:00:00Z'));
check('day_of_nonsense', m.day('soon') === '' && m.day(null) === '');
check('commit_short', m.shortCommit('0123456789abcdef0123456789abcdef01234567') === '0123456789');
check('commit_dirty', m.shortCommit('0123456789abcdef0123456789abcdef01234567-dirty') === '0123456789, with local changes');
check('commit_unknown', [null, '', 'unknown', 'main'].every((c) => m.shortCommit(c) === 'unknown'));
check('platform', m.platformName('wsl') === 'Windows (WSL)' && m.platformName('zzz') === 'Ubuntu');

// progress
const order = ['preflight', 'downloading', 'verifying', 'backing_up', 'installing', 'checking', 'committing'];
for (const [n, state] of order.entries()) {
  const rows = m.progressRows(at(state));
  check(`step_${state}`, rows.length === 7 && rows.every((r, i) => r.state === (i < n ? 'done' : i === n ? 'now' : 'next')), rows);
}
let rows = m.progressRows(at('starting'));
check('starting', rows.length === 8 && rows[0].state === 'now' && rows.slice(1).every((r) => r.state === 'next'), rows);
for (const state of ['rolling_back', 'recovering']) {
  rows = m.progressRows(at(state));
  check(`going_back_${state}`, rows.length === 2 && rows[0].state === 'failed' && rows[1].state === 'now' && rows[1].label.includes('0.2.0'), rows);
}
check('installer_line', m.installerLine(at('installing', { lines: ['a', '[cybertron] Installing packages'] })) === 'Installing packages');
check('no_installer_line', m.installerLine(at('checking', { lines: ['a'] })) === '' && m.installerLine(at('installing')) === '');

// results
check('result_done', m.resultOf(at('done', { warnings: ['x'] })).kind === 'ok' && m.resultOf(at('done', { warnings: ['x'] })).warnings[0] === 'x');
let r = m.resultOf(at('rolled_back', { message: 'The new version did not start.' }));
check('result_rolled_back', r.kind === 'warn' && r.title.includes('went back to 0.2.0') && r.text === 'The new version did not start.', r);
r = m.resultOf(at('rollback_failed', { message: 'Do this.' }));
check('result_rollback_failed', r.kind === 'error' && r.title.includes('so did going back') && r.text === 'Do this.', r);
check('result_failed', m.resultOf(at('failed')).kind === 'error');
check('result_cancelled', m.resultOf(at('cancelled', { message: 'Time is up.' })).text === 'Time is up. Nothing was changed.');
check('no_result', [...order, 'none', 'waiting', 'starting'].every((s) => m.resultOf(at(s)) === null));

// the last check
const found = { at: '2027-01-01T10:00:00Z', message: 'Why.', tag: 'v0.3.0', version: '0.3.0', notes: 'N', released_at: '2027-01-01T00:00:00Z', expires_at: '2027-04-01T00:00:00Z' };
let c = m.checkResult({ ...found, outcome: 'available' });
check('available', c.kind === 'ok' && c.tag === 'v0.3.0' && c.notes === 'N' && c.released === 'Jan 1, 2027' && c.validUntil === 'Apr 1, 2027', c);
for (const outcome of ['current', 'older', 'none', 'manual', 'no_key', 'expired', 'replay', 'future', 'error']) {
  c = m.checkResult({ ...found, outcome });
  check(`no_upgrade_offer_${outcome}`, c && c.title && c.text && c.tag === '', c);
}
check('unconfirmed', ['expired', 'replay', 'future'].every((outcome) => m.checkResult({ ...found, outcome }).title === 'Could not confirm the latest release'));
check('manual_has_notes', m.checkResult({ ...found, outcome: 'manual' }).notes === 'N' && m.checkResult({ ...found, outcome: 'manual' }).manual === true);
const said = (outcome, message) => m.checkResult({ ...found, outcome, message }).text;
check('not_twice_expired', said('expired', 'Could not confirm the latest release. The newest one offered (v0.3.0) expired on 2026-12-01.') === 'The newest one offered (v0.3.0) expired on 2026-12-01.');
check('not_twice_manual', said('manual', 'v0.3.0 has to be installed by hand: it needs a newer Ubuntu.') === 'It needs a newer Ubuntu.');
const other = 'v0.3.0 needs updater 0.3.0 or newer, and this grid has 0.2.0.';
check('manual_otherwise_as_it_is', said('manual', other) === other, said('manual', other));
check('no_check_yet', m.checkResult(null) === null && m.checkResult({ outcome: 'zzz' }) === null);

// web upgrades off
const off = { allowed: false, reason: 'They are switched off.', command: 'sudo bash /opt/x.sh --on' };
check('policy_allowed', m.policyHelp({ allowed: true }, 'lima', 'none') === null);
check('policy_mac', m.policyHelp(off, 'lima', 'password').command === '~/.cybertron/bin/cybertron shell sudo bash /opt/x.sh --on');
check('policy_windows', m.policyHelp(off, 'wsl', 'password').command === 'wsl -d Cybertron -u root bash /opt/x.sh --on');
check('policy_linux', m.policyHelp(off, 'linux', 'password').command === off.command);
check('policy_no_login', m.policyHelp(off, 'linux', 'none').note.includes('no login') && m.policyHelp(off, 'linux', 'password').note === '');
c = m.policyHelp({ allowed: false, reason: 'Not on this computer.', command: '' }, 'linux', 'none');
check('policy_without_command', c.command === '' && c.text === 'Not on this computer.', c);

// launcher and programs
check('launcher', m.launcherText(null) === null && m.launcherText({ kind: 'mac', version: '0.1.0', wanted: '0.2.0', command: 'x' }).text.includes('version 0.1.0')
  && m.launcherText({ kind: 'windows', version: '', wanted: '0.2.0', command: 'x' }).text.includes('not known'));
const ada = { name: 'Ada', status: 'working', queued: 0 };
const bob = { name: 'Bob', status: 'waiting_user', queued: 2 };
check('doing', m.doing(ada) === 'working' && m.doing(bob) === 'waiting for your answer, 2 messages queued', m.doing(bob));
check('help_wait', !m.runningHelp('wait', [ada]).includes('needs you') && m.runningHelp('wait', [ada, bob]).includes('Bob needs you first.'));
check('help_queued', m.runningHelp('stop', [bob]).includes('do not start by themselves') && !m.runningHelp('stop', [ada]).includes('Queued'));
console.log(JSON.stringify(results));
"""

VIEW = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);

// --- a DOM just big enough for the view and its dialog ------------------------------------------
class TextNode { constructor(text) { this.text = text; this.parentNode = null; } get textContent() { return this.text; } }
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.className = ''; this.childNodes = []; this.attrs = {}; this.listeners = {};
    this.dataset = {}; this.parentNode = null; this.hidden = false; this.disabled = false; this.checked = false; this.open = false;
    this.value = ''; this.type = ''; this.name = ''; this.id = ''; this.title = ''; this.tabIndex = -1;
    const names = () => new Set(this.className.split(/\s+/).filter(Boolean));
    const put = (set) => { this.className = [...set].join(' '); };
    this.classList = {
      add: (c) => put(names().add(c)), remove: (c) => { const s = names(); s.delete(c); put(s); }, contains: (c) => names().has(c),
      toggle: (c, on) => { const s = names(); if (on) s.add(c); else s.delete(c); put(s); },
    };
  }
  get firstChild() { return this.childNodes[0] || null; }
  get children() { return this.childNodes.filter((n) => n instanceof El); }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(''); }
  set textContent(text) { this.childNodes = text === '' ? [] : [new TextNode(String(text))]; }
  setAttribute(k, v) { this.attrs[k] = v; if (k === 'class') this.className = v; }
  removeAttribute(k) { delete this.attrs[k]; }
  append(...kids) {
    for (const kid of kids) {
      const node = typeof kid === 'string' ? new TextNode(kid) : kid;
      if (node.parentNode) node.parentNode.removeChild(node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  removeChild(node) { this.childNodes = this.childNodes.filter((n) => n !== node); node.parentNode = null; return node; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  contains(node) { return this.childNodes.some((n) => n === node || (n instanceof El && n.contains(node))); }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  fire(type) { for (const fn of this.listeners[type] || []) fn({ type, target: this, preventDefault() {} }); }
  focus() { focused = this; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
}
let focused = null;
let reloaded = 0;
globalThis.Node = class { static [Symbol.hasInstance](x) { return x instanceof El || x instanceof TextNode; } };
const body = new El('body');
globalThis.document = {
  body, createElement: (tag) => new El(tag), createElementNS: (_, tag) => new El(tag), getElementById: () => null,
  querySelectorAll: () => [], querySelector: () => null, addEventListener() {}, visibilityState: 'visible',
  get activeElement() { return focused && !focused.disabled ? focused : body; }, // disabling a button takes its focus
};
globalThis.window = globalThis;
globalThis.location = { reload() { reloaded += 1; }, hash: '', pathname: '/', href: 'http://grid/' };
const realTimeout = globalThis.setTimeout;
const flush = async () => { for (let i = 0; i < 12; i += 1) await new Promise((r) => realTimeout(r, 0)); };
let timers = new Map();
let timerId = 0;
globalThis.setTimeout = (fn, ms) => { timers.set(timerId += 1, { fn, ms }); return timerId; };
globalThis.clearTimeout = (id) => { timers.delete(id); };
const polls = () => [...timers.values()].filter((t) => t.ms === 2000 || t.ms === 10000);
const poll = async () => { const [id, t] = [...timers].find(([, x]) => x.ms === 2000 || x.ms === 10000); timers.delete(id); t.fn(); await flush(); };

// --- a server ---------------------------------------------------------------------------------
const sent = [];
let down = false;
let refuse = null; // [status, error] for the next POST
const idle = { state: 'none', active: false, frozen: false, interrupted: false, installed: '0.2.0', warnings: [], lines: [] };
const grid = {
  installed: { version: '0.2.0', platform: 'linux', commit: '0123456789abcdef0123456789abcdef01234567', installed_at: '2027-01-01T08:00:00Z' },
  policy: { allowed: true, reason: '', command: '' }, last_check: null, launcher: null, running: [], status: idle,
};
const evil = '<img src=x onerror=alert(1)>\n# Changes\n- one';
const available = { at: '2027-01-01T10:00:00Z', outcome: 'available', message: '', tag: 'v0.3.0', version: '0.3.0', notes: evil, released_at: '2027-01-01T00:00:00Z', expires_at: '2027-04-01T00:00:00Z' };
const upgrade = (state, more = {}) => ({ ...idle, state, active: true, frozen: true, tag: 'v0.3.0', from_version: '0.2.0', ...more });
globalThis.fetch = async (url, init = {}) => {
  const method = init.method || 'GET';
  const data = init.body ? JSON.parse(init.body) : null;
  sent.push({ url: String(url), method, data });
  if (down) throw new TypeError('no connection');
  const answer = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
  if (method === 'POST' && refuse) { const [status, error] = refuse; refuse = null; return answer({ error }, status); }
  switch (`${method} ${url}`) {
    case 'GET /api/update': return answer(grid);
    case 'GET /api/update/status': return answer(grid.status);
    case 'POST /api/update/check': grid.last_check = available; return answer({ last_check: available });
    case 'POST /api/update/apply': grid.status = upgrade('starting'); return answer({ status: grid.status }, 202);
    case 'POST /api/update/cancel': grid.status = { ...idle, state: 'cancelled', tag: 'v0.3.0', message: '', finished_at: new Date().toISOString() }; return answer({ status: grid.status });
    default: return answer({ error: `no route ${method} ${url}` }, 404);
  }
};

const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${JSON.stringify(detail)}`; };
const store = await mod('store.js');
const { mountUpdates } = await mod('views/updates.js');
store.applySnapshot({ version: '0.2.0', auth: 'none' });
const shown = (node) => (node.hidden ? '' : node.childNodes.map((n) => (n instanceof El ? shown(n) : n.textContent)).join(' '));
const page = new El('div');
const text = () => shown(page);
const buttonOf = (node, label) => node.all().find((n) => n.tagName === 'BUTTON' && shown(n).includes(label));
const offered = (label) => { const b = buttonOf(page, label); let n = b; while (n) { if (n.hidden) return null; n = n.parentNode; } return b; };
const click = async (node) => { node.fire('click'); await flush(); };
const dialog = () => body.children.find((n) => n.tagName === 'DIALOG');
const posts = () => sent.filter((s) => s.method === 'POST');

// --- what is installed -----------------------------------------------------------------------
const view = mountUpdates(page);
await flush();
check('installed', text().includes('0.2.0') && text().includes('0123456789') && text().includes('Ubuntu'), text());
check('nothing_asked_by_itself', posts().length === 0);
check('no_result_yet', !text().includes('Last upgrade') && !text().includes('Result of the upgrade'), text());
check('no_offer_before_a_check', !offered('Upgrade to'));
check('slow_poll', polls().length === 1 && polls()[0].ms === 10000, polls());

// --- a check that finds something; its notes are text, not HTML -------------------------------
await click(offered('Check for updates'));
check('available', text().includes('Version 0.3.0 is available') && text().includes('Released Jan 1, 2027. Valid until Apr 1, 2027.'), text());
check('focus_after_check', focused === offered('Check for updates'));
check('spoken_after_check', page.all().find((n) => n.attrs.role === 'status').textContent === 'Version 0.3.0 is available');
const notes = page.all().find((n) => n.tagName === 'PRE');
check('notes_are_text', notes && notes.textContent === evil && notes.children.length === 0 && !page.all().some((n) => n.tagName === 'IMG'));
check('offer', Boolean(offered('Upgrade to 0.3.0')));

// --- web upgrades off ---------------------------------------------------------------------------
grid.policy = { allowed: false, reason: 'They are switched off.', command: 'sudo bash /opt/x.sh --on' };
await click(offered('Check for updates'));
check('off_no_offer', !offered('Upgrade to') && text().includes('Upgrades from the web are off') && text().includes('sudo bash /opt/x.sh --on'), text());
check('off_still_shows_version', text().includes('Version 0.3.0 is available'));
grid.policy = { allowed: true, reason: '', command: '' };

// --- a check that fails ----------------------------------------------------------------------------
refuse = [502, 'GitHub could not be reached.'];
grid.last_check = { at: '2027-01-01T11:00:00Z', outcome: 'error', message: 'GitHub could not be reached.' };
await click(offered('Check for updates'));
check('check_failed', text().includes('The check did not work') && text().includes('GitHub could not be reached. Nothing was changed.') && !offered('Upgrade to'), text());
await click(offered('Check for updates'));

// --- the question before it starts ------------------------------------------------------------------
await click(offered('Upgrade to 0.3.0'));
let d = dialog();
check('asks_first', d && d.open && posts().every((p) => p.url !== '/api/update/apply'), posts());
check('says_it_goes_back', shown(d).includes('goes back to version 0.2.0 by itself') && shown(d).includes('the data from just before the upgrade'), shown(d));
check('careful_focus', focused === buttonOf(d, 'Not now'));
await click(buttonOf(d, 'Not now'));
check('not_now_sends_nothing', !dialog() && posts().every((p) => p.url !== '/api/update/apply'));
check('focus_after_not_now', focused === offered('Upgrade to 0.3.0'));

grid.running = [{ id: 1, name: 'Ada', status: 'working', queued: 1 }];
await click(offered('Upgrade to 0.3.0'));
d = dialog();
check('lists_programs', shown(d).includes('One program is working:') && shown(d).includes('Ada') && shown(d).includes('1 message queued'), shown(d));
refuse = [409, 'Another release is the newest one now.'];
await click(buttonOf(d, 'Upgrade to 0.3.0'));
check('refusal_is_shown', dialog() === d && shown(d).includes('Another release is the newest one now.'), shown(d));
check('asked_to_wait', JSON.stringify(posts().at(-1).data) === JSON.stringify({ tag: 'v0.3.0', confirm: true, running: 'wait' }), posts().at(-1));
const stop = d.all().filter((n) => n.tagName === 'INPUT').find((n) => n.value === 'stop');
stop.checked = true;
stop.fire('change');
check('stop_is_explained', shown(d).includes('Their work ends now, as with Stop.'), shown(d));
grid.running = [];
await click(buttonOf(d, 'Upgrade to 0.3.0'));
check('started', !dialog() && JSON.stringify(posts().at(-1).data) === JSON.stringify({ tag: 'v0.3.0', confirm: true, running: 'stop' }), posts().at(-1));

// --- progress, also while the server is away --------------------------------------------------------
check('progress', text().includes('Upgrading to 0.3.0') && text().includes('Start the updater'), text());
check('nothing_else_offered', !offered('Check for updates') && !offered('Upgrade to'));
check('fast_poll', polls().length === 1 && polls()[0].ms === 2000, polls());
grid.status = upgrade('installing', { lines: ['[cybertron] <b>Packages</b>'] });
await poll();
check('installer_line_is_text', text().includes('<b>Packages</b>') && !page.all().some((n) => n.tagName === 'B'), text());
down = true;
await poll();
check('restarting', text().includes('Restarting. This page goes on by itself.') && polls().length === 1, text());
const realNow = Date.now;
Date.now = () => realNow() + 6 * 60 * 1000;
await poll();
check('long_gone', text().includes('has not answered for some minutes') && text().includes('journalctl') && !text().includes('Restarting.'), text());
Date.now = realNow;
down = false;
grid.status = upgrade('checking');
await poll();
check('back_again', !text().includes('Restarting') && page.all().filter((n) => n.attrs['aria-current'] === 'step').length === 1, text());
check('not_interrupted', !text().includes('was interrupted'));
grid.status = upgrade('checking', { interrupted: true, command: 'sudo systemctl start x.service' });
await poll();
check('interrupted', text().includes('The upgrade was interrupted') && text().includes('sudo systemctl start x.service'), text());
check('interrupted_is_not_going_on', !text().includes('the upgrade goes on') && !page.all().some((n) => n.className.includes('spinner'))
  && page.all().filter((n) => n.className.includes('is-failed')).length === 1, text());

// --- success ------------------------------------------------------------------------------------------
grid.installed = { ...grid.installed, version: '0.3.0' };
grid.last_check = { ...available, outcome: 'current' };
grid.status = { ...idle, state: 'done', tag: 'v0.3.0', version: '0.3.0', from_version: '0.2.0', installed: '0.3.0', warnings: ['Look at the clock.'], finished_at: new Date().toISOString() };
await poll();
check('done', text().includes('The upgrade to 0.3.0 is done') && text().includes('Look at the clock.') && text().includes('Cybertron is up to date'), text());
await click(offered('Reload'));
check('reload', reloaded === 1);

// --- a failure that went back: same version as this page, so there is nothing to reload -----------------
grid.status = upgrade('rolling_back');
await poll();
check('going_back', text().includes('The upgrade to 0.3.0 did not work') && text().includes('Go back to 0.2.0'), text());
grid.installed = { ...grid.installed, version: '0.2.0' };
grid.status = { ...idle, state: 'rolled_back', tag: 'v0.3.0', from_version: '0.2.0', message: 'The new version did not start.', finished_at: new Date().toISOString() };
await poll();
check('rolled_back', text().includes('went back to 0.2.0') && text().includes('The new version did not start.') && text().includes('Version 0.2.0 is running.') && !offered('Reload'), text());

// --- waiting and its Cancel -----------------------------------------------------------------------------
grid.status = upgrade('waiting', { frozen: false, running: [{ id: 2, name: 'Bob', status: 'waiting_user', queued: 0 }], deadline: '2027-01-01T12:00:00Z', starts_in: 0 });
await poll();
check('waiting', text().includes('Upgrade to 0.3.0 is waiting') && text().includes('Bob') && text().includes('waiting for your answer'), text());
await click(offered('Cancel the upgrade'));
check('cancelled', text().includes('The upgrade to 0.3.0 was cancelled') && posts().at(-1).url === '/api/update/cancel', text());

// --- an upgrade that this page slept through ----------------------------------------------------------------
grid.installed = { ...grid.installed, version: '0.3.0' };
grid.status = { ...idle, state: 'done', tag: 'v0.3.0', version: '0.3.0', installed: '0.3.0', finished_at: new Date().toISOString() };
await poll();
check('missed_upgrade', text().includes('The upgrade to 0.3.0 is done') && !text().includes('0.2.0') && Boolean(offered('Reload')), text());
grid.installed = { ...grid.installed, version: '0.2.0' };

// --- an old result goes below; leaving the tab ends the polling --------------------------------------------
view.destroy();
check('no_poll_after_leaving', polls().length === 0, polls());
const page2 = new El('div');
grid.status = { ...grid.status, state: 'done', finished_at: '2026-12-01T10:00:00Z' };
const view2 = mountUpdates(page2);
await flush();
check('old_result', shown(page2).includes('Last upgrade') && shown(page2).indexOf('Last upgrade') > shown(page2).indexOf('Installed'), shown(page2));
view2.destroy();

// --- no answer at all ------------------------------------------------------------------------------------------
down = true;
const page3 = new El('div');
const view3 = mountUpdates(page3);
await flush();
check('load_error', Boolean(buttonOf(page3, 'Try again')), shown(page3));
down = false;
await click(buttonOf(page3, 'Try again'));
check('load_again', shown(page3).includes('Installed'), shown(page3));
view3.destroy();
console.log(JSON.stringify(results));
"""


class _Harness(unittest.TestCase):
    SOURCE = ""
    results: dict

    @classmethod
    def setUpClass(cls):
        if not cls.SOURCE:
            raise unittest.SkipTest("base class")
        node = _node()
        if not node:
            raise unittest.SkipTest("needs Node >= 22 on the dev machine")
        proc = subprocess.run([node, "--input-type=module", "-", str(WEB)], input=cls.SOURCE,
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f"harness crashed:\n{proc.stdout}\n{proc.stderr}")
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def check_all(self, at_least: int) -> None:
        self.assertGreaterEqual(len(self.results), at_least)
        for name, value in self.results.items():
            with self.subTest(name):
                self.assertIs(value, True, value)


class UpdateTextTests(_Harness):
    SOURCE = TEXTS

    def test_all(self):
        self.check_all(48)


class UpdateViewTests(_Harness):
    SOURCE = VIEW

    def test_all(self):
        self.check_all(38)


class UpdateTabStaticTests(unittest.TestCase):
    def setUp(self):
        self.view = strip_js_comments((WEB / "js" / "views" / "updates.js").read_text(encoding="utf-8"))
        self.settings = strip_js_comments((WEB / "js" / "views" / "settings.js").read_text(encoding="utf-8"))

    def test_the_tab_is_between_audit_log_and_account(self):
        ids = re.findall(r"\{ id: '([\w-]+)', label:", self.settings)
        self.assertEqual(ids[ids.index("audit"):], ["audit", "updates", "account"])
        self.assertIn("{ id: 'updates', label: 'Updates', mount: mountUpdates }", self.settings)

    def test_an_upgrade_is_only_started_from_the_dialog(self):
        self.assertEqual(self.view.count("'/api/update/apply'"), 1)
        dialog = self.view[self.view.index("function askForUpgrade("):self.view.index("export function mountUpdates(")]
        self.assertIn("'/api/update/apply'", dialog)
        self.assertIn("confirm: true", dialog)

    def test_the_page_never_asks_the_release_site(self):
        """The server does that, and only when somebody presses the button."""
        for name in ("views/updates.js", "update-texts.js"):
            self.assertNotRegex((WEB / "js" / name).read_text(encoding="utf-8"), r"https?://")


if __name__ == "__main__":
    unittest.main()
