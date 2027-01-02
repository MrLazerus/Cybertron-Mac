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

from node_support import NODE_FILTER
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
for (const interrupted of [false, true]) {
  rows = m.progressRows(at('unknown', { interrupted }));
  check(`unreadable_${interrupted}`, rows.length === 1 && rows[0].state === (interrupted ? 'failed' : 'now') && rows[0].label.includes('cannot be read'), rows);
}
check('installer_line', m.installerLine(at('installing', { lines: ['a', '[cybertron] Installing packages'] })) === 'Installing packages');
check('no_installer_line', m.installerLine(at('checking', { lines: ['a'] })) === '' && m.installerLine(at('installing')) === '');

// results
check('result_done', m.resultOf(at('done', { warnings: ['x'] })).kind === 'ok' && m.resultOf(at('done', { warnings: ['x'] })).warnings[0] === 'x');
let r = m.resultOf(at('rolled_back', { message: 'The new version did not start.' }));
check('result_rolled_back', r.kind === 'warn' && r.title.includes('went back to 0.2.0') && r.text === 'The new version did not start.', r);
check('result_details', r.details.length === 0 && m.resultOf(at('rolled_back', { details: ['x'] })).details[0] === 'x', r);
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
check('policy_allowed', m.policyHelp({ allowed: true, can_switch: true }) === null && m.policyHelp(null) === null);
check('policy_off_has_a_switch', m.policyHelp({ allowed: false, reason: 'Off.', can_switch: true }) === null);
c = m.policyHelp({ allowed: false, reason: 'Somebody has locked it.', locked: true, can_switch: false });
check('policy_locked', c.title === 'Upgrades from this page are locked' && c.text === 'Somebody has locked it.', c);
c = m.policyHelp({ allowed: false, reason: 'Not on this computer.', can_switch: false });
check('policy_not_possible', c.title.includes('not possible here') && c.text === 'Not on this computer.', c);
check('switch_question', m.webSwitchQuestion('none').detail.includes('no login') && m.webSwitchQuestion('password').detail === null
  && m.webSwitchQuestion('none').careful === true && m.webSwitchQuestion('none').message.includes('Nothing is installed now.'));
check('switch_info', ['does', 'changes', 'off'].every((k) => m.WEB_SWITCH.info[k]) && Object.values(m.WEB_SWITCH.info).join(' ').split(' ').length <= 70);
check('no_command_for_the_switch', !/sudo|gridctl|provision|[/~]/.test(JSON.stringify([m.WEB_SWITCH, m.webSwitchQuestion('none')]).replaceAll('\\u', '')));

// commands of the grid machine, seen from the computer that hosts it
const log = 'sudo journalctl -u x';
check('on_host_mac', m.onHost(log, 'lima').command === '~/.cybertron/bin/cybertron shell sudo journalctl -u x' && m.onHost(log, 'lima').where === 'in Terminal on the Mac');
check('on_host_windows', m.onHost(log, 'wsl').command === 'wsl -d Cybertron -u root journalctl -u x' && m.onHost(log, 'wsl').where.includes('PowerShell'));
check('on_host_linux', ['linux', 'zzz'].every((p) => m.onHost(log, p).command === log && m.onHost(log, p).where === 'on the grid machine'));
check('shell_hint', m.shellHint('Free some space, then run: sudo apt clean', 'lima').command === '~/.cybertron/bin/cybertron shell'
  && m.shellHint('See journalctl -u x.', 'wsl').command === 'wsl -d Cybertron -u root' && m.shellHint('See journalctl -u x.', 'wsl').text.includes('PowerShell'));
check('no_shell_hint', m.shellHint('See journalctl -u x.', 'linux') === null && m.shellHint('The new version did not start.', 'lima') === null);

// giving empty space back first
check('space_note', m.spaceNote(null) === '' && m.spaceNote({ empty_bytes: 0, first: false }) === '' && m.spaceNote({ empty_bytes: 5e8, first: true }).includes('up to 3 minutes')
  && m.spaceNote({ empty_bytes: 5e8, first: false }) === 'About 500 MB of the backup will be empty space. You can give it back first in Settings > Storage.', m.spaceNote({ empty_bytes: 5e8, first: false }));
check('wait_text', m.waitText({ starts_in: 0 }) === 'It starts now.' && m.waitText({ starts_in: 9 }).includes('within a minute')
  && m.waitText({ preparing: 'space' }).includes('so the backup is smaller') && m.waitText({ preparing: 'tidying' }).includes('still tidying'));

// launcher and programs
check('launcher', m.launcherText(null) === null && m.launcherText({ kind: 'mac', version: '0.1.0', wanted: '0.2.0', command: 'x' }).text.includes('is version 0.1.0, and the newest release needs 0.2.0')
  && m.launcherText({ kind: 'windows', version: '', wanted: '0.2.0', command: 'x' }).text.includes('not known'));
check('launcher_installs_too', m.launcherText({ kind: 'mac', version: '0.1.0', wanted: '0.2.0', command: 'x' }).text.includes('It also installs the version in that folder on the grid'));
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
  contains(node) { return node === this || this.childNodes.some((n) => n === node || (n instanceof El && n.contains(node))); }
  closest() { let n = this; while (n && !n.hidden) n = n.parentNode; return n; } // only asked for '[hidden]'
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  fire(type, more = {}) { for (const fn of this.listeners[type] || []) fn({ type, target: this, preventDefault() {}, stopPropagation() {}, ...more }); }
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
  // what is removed or disabled loses the focus
  get activeElement() { return focused && !focused.disabled && body.contains(focused) ? focused : body; },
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
const poll = async () => { const [id, t] = [...timers].find(([, x]) => x.ms === 2000 || x.ms === 10000) || []; timers.delete(id); t?.fn(); await flush(); };

// --- a server ---------------------------------------------------------------------------------
const sent = [];
let down = false;
let refuse = null; // [status, error] for the next POST
let broken = 0; // the status of every GET
let brokenUrl = ''; // or only of this one
let silent = ''; // method and path of what takes the connection and never answers
let gate = null; // POST /api/update/apply waits for it
const limits = []; // the time limits of the requests; the test lets them end itself
AbortSignal.timeout = (ms) => { const c = new AbortController(); limits.push({ ms, end: () => c.abort(new DOMException('too late', 'TimeoutError')) }); return c.signal; };
const tooLate = async (limit = limits.at(-1)) => { limit.end(); await flush(); };
const idle = { state: 'none', active: false, frozen: false, interrupted: false, installed: '0.2.0', warnings: [], lines: [] };
const grid = {
  installed: { version: '0.2.0', platform: 'linux', commit: '0123456789abcdef0123456789abcdef01234567', installed_at: '2027-01-01T08:00:00Z' },
  policy: { allowed: true, reason: '', locked: false, can_switch: true }, last_check: null, launcher: null, running: [], status: idle,
};
const evil = '<img src=x onerror=alert(1)>\n# Changes\n- one';
const available = { at: '2027-01-01T10:00:00Z', outcome: 'available', message: '', tag: 'v0.3.0', version: '0.3.0', notes: evil, released_at: '2027-01-01T00:00:00Z', expires_at: '2027-04-01T00:00:00Z' };
const upgrade = (state, more = {}) => ({ ...idle, state, active: true, frozen: true, tag: 'v0.3.0', from_version: '0.2.0', ...more });
globalThis.fetch = async (url, init = {}) => {
  const method = init.method || 'GET';
  const data = init.body ? JSON.parse(init.body) : null;
  sent.push({ url: String(url), method, data, signal: init.signal });
  if (down) throw new TypeError('no connection');
  if (silent === `${method} ${url}`) return new Promise((_, reject) => { init.signal.addEventListener('abort', () => reject(init.signal.reason)); });
  const answer = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
  if (method === 'POST' && refuse) { const [status, error] = refuse; refuse = null; return answer({ error }, status); }
  if (method === 'GET' && broken && (!brokenUrl || brokenUrl === url)) return answer({ error: 'Not now' }, broken);
  switch (`${method} ${url}`) {
    case 'GET /api/update': return answer(grid);
    case 'GET /api/update/status': return answer(grid.status);
    case 'POST /api/update/check': grid.last_check = available; return answer({ last_check: available });
    case 'POST /api/update/apply': await gate; grid.status = upgrade('starting'); return answer({ status: grid.status }, 202);
    case 'POST /api/update/web': grid.policy = { ...grid.policy, allowed: data.on, reason: data.on ? '' : OFF }; return answer({ policy: grid.policy });
    case 'POST /api/update/cancel': grid.status = { ...idle, state: 'cancelled', tag: 'v0.3.0', message: '', finished_at: new Date().toISOString() }; return answer({ status: grid.status });
    default: return answer({ error: `no route ${method} ${url}` }, 404);
  }
};

const OFF = 'Upgrades from this page are switched off.';
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${JSON.stringify(detail)}`; };
const store = await mod('store.js');
const { mountUpdates } = await mod('views/updates.js');
store.applySnapshot({ version: '0.2.0', auth: 'none' });
const shown = (node) => (node.hidden ? '' : node.childNodes.map((n) => (n instanceof El ? shown(n) : n.textContent)).join(' '));
const page = new El('div');
body.append(page);
const text = () => shown(page);
const buttonOf = (node, label) => node.all().find((n) => n.tagName === 'BUTTON' && shown(n).includes(label));
const offered = (label) => { const b = buttonOf(page, label); let n = b; while (n) { if (n.hidden) return null; n = n.parentNode; } return b; };
const click = async (node) => { if (!node.disabled) node.fire('click'); await flush(); };
const dialog = () => body.children.find((n) => n.tagName === 'DIALOG');
const posts = () => sent.filter((s) => s.method === 'POST');
const spoken = () => page.all().find((n) => n.attrs.role === 'status').textContent;

// --- what is installed -----------------------------------------------------------------------
const view = mountUpdates(page);
await flush();
check('installed', text().includes('0.2.0') && text().includes('0123456789') && text().includes('Ubuntu'), text());
check('nothing_asked_by_itself', posts().length === 0);
check('no_result_yet', !text().includes('Last upgrade') && !text().includes('Result of the upgrade'), text());
check('no_offer_before_a_check', !offered('Upgrade to'));
check('slow_poll', polls().length === 1 && polls()[0].ms === 10000, polls());

// --- a check that finds something; its notes are text, not HTML -------------------------------
offered('Check for updates').focus();
await click(offered('Check for updates'));
check('available', text().includes('Version 0.3.0 is available') && text().includes('Released Jan 1, 2027. Valid until Apr 1, 2027.'), text());
check('focus_after_check', document.activeElement === offered('Check for updates'));
check('spoken_after_check', spoken() === 'Version 0.3.0 is available');
const notes = page.all().find((n) => n.tagName === 'PRE');
check('notes_are_text', notes && notes.textContent === evil && notes.children.length === 0 && !page.all().some((n) => n.tagName === 'IMG'));
check('notes_have_a_name', notes.attrs['aria-label'] === 'Release notes', notes.attrs);
check('offer', Boolean(offered('Upgrade to 0.3.0')));

// --- web upgrades off ---------------------------------------------------------------------------
const toggle = page.all().find((n) => n.tagName === 'INPUT' && n.attrs.role === 'switch');
const visible = (node) => { let n = node; while (n) { if (n.hidden) return false; n = n.parentNode; } return true; };
check('the_switch_is_on', visible(toggle) && toggle.checked);
toggle.focus();
await click(toggle); // off: at once, without a question
check('off_needs_no_question', !dialog() && JSON.stringify(posts().at(-1).data) === '{"on":false}' && !toggle.checked, posts().at(-1));
check('off_no_offer', !offered('Upgrade to') && text().includes('To install it, switch on "Upgrades from this page" below.') && !text().includes('sudo'), text());
check('off_still_shows_version', text().includes('Version 0.3.0 is available'));
await click(toggle);
check('on_asks', shown(dialog()).includes('Allow upgrades from this page?') && shown(dialog()).includes('This grid has no login') && !toggle.checked, shown(dialog()));
check('on_starts_at_cancel', document.activeElement === buttonOf(dialog(), 'Cancel'));
await click(buttonOf(dialog(), 'Cancel'));
check('a_no_changes_nothing', !toggle.checked && document.activeElement === toggle && posts().at(-1).data.on === false);
await click(toggle);
refuse = [409, 'An upgrade is running.'];
await click(buttonOf(dialog(), 'Allow upgrades'));
check('a_refusal_leaves_it_off', !toggle.checked && shown(body).includes('An upgrade is running.') && document.activeElement === toggle);
await click(toggle);
await click(buttonOf(dialog(), 'Allow upgrades'));
check('on', toggle.checked && Boolean(offered('Upgrade to 0.3.0')) && JSON.stringify(posts().at(-1).data) === '{"on":true,"confirm":true}', posts().at(-1));
grid.policy = { ...grid.policy, allowed: false, reason: OFF }; // in another browser
grid.status = { ...idle, web_upgrades: false };
await poll();
check('seen_from_another_page', !toggle.checked && !offered('Upgrade to'), text());
grid.policy = { allowed: false, reason: 'They are locked on this computer.', locked: true, can_switch: false };
await click(offered('Check for updates'));
check('locked_no_switch', !visible(toggle) && text().includes('Upgrades from this page are locked') && !offered('Upgrade to'), text());
grid.status = idle;
grid.policy = { allowed: true, reason: '', locked: false, can_switch: true };
grid.launcher = { kind: 'mac', version: '0.1.0', wanted: '0.2.0', command: 'bash mac/cybertron upgrade' };
store.emit('resync');
await flush();
check('on_after_a_restart', toggle.checked && visible(toggle) && Boolean(offered('Upgrade to 0.3.0')), text());
check('the_switch_is_never_built_again', page.all().filter((n) => n.attrs.role === 'switch').length === 1 && page.contains(toggle));
check('launcher_note', text().includes('The Cybertron launcher on your Mac is version 0.1.0') && text().includes('bash mac/cybertron upgrade'), text());
[broken, brokenUrl] = [503, '/api/update'];
grid.launcher = { ...grid.launcher, version: '0.1.5' };
store.emit('resync');
await flush();
await poll();
check('asked_again_soon', text().includes('is version 0.1.0') && polls().length === 1 && polls()[0].ms === 2000, polls());
broken = 0;
await poll();
check('until_it_works', text().includes('is version 0.1.5') && polls()[0].ms === 10000, polls());
await poll();
check('and_then_no_more', sent.at(-1).url === '/api/update/status', sent.at(-1));
grid.launcher = null;

// --- an offer that is gone: the server has forgotten it with a restart -------------------------------
grid.last_check = null;
await click(offered('Upgrade to 0.3.0'));
check('offer_is_gone', !dialog() && !offered('Upgrade to') && shown(body).includes('Something has changed since this page was loaded'), shown(body));
check('focus_after_that', document.activeElement === offered('Check for updates'));
await click(offered('Check for updates'));
grid.policy = { allowed: false, reason: OFF, locked: false, can_switch: true };
await click(offered('Upgrade to 0.3.0'));
check('not_allowed_any_more', !dialog() && shown(body).includes(`Nothing was started. ${OFF}`), shown(body));
grid.policy = { allowed: true, reason: '', locked: false, can_switch: true };
await click(offered('Check for updates'));
grid.status = upgrade('preflight');
await click(offered('Upgrade to 0.3.0'));
check('somebody_else_was_first', !dialog() && shown(body).includes('An upgrade was started in the meantime') && text().includes('Upgrading to 0.3.0'), shown(body));
grid.status = idle;
await poll();
broken = 503;
offered('Upgrade to 0.3.0').focus();
await click(offered('Upgrade to 0.3.0'));
check('focus_when_it_cannot_ask', !dialog() && document.activeElement === offered('Upgrade to 0.3.0'), document.activeElement.className);
[broken, brokenUrl] = [0, ''];

// --- a check that fails ----------------------------------------------------------------------------
const unreachable = 'The update server could not be reached. Check the internet connection and try again.';
refuse = [502, unreachable];
grid.last_check = { at: '2027-01-01T11:00:00Z', outcome: 'error', message: unreachable };
await click(offered('Check for updates'));
check('check_failed', text().includes('The check did not work') && text().includes(unreachable + ' Nothing was changed.') && !offered('Upgrade to'), text());
await click(offered('Check for updates'));
silent = 'POST /api/update/check';
await click(offered('Check for updates'));
const checkLimit = limits.at(-1);
check('a_check_can_take_a_while', checkLimit.ms === 180000 && spoken() === '', checkLimit.ms);
await poll();
check('nothing_old_is_said_meanwhile', spoken() === '', spoken());
await tooLate(checkLimit);
check('a_check_gives_up', !offered('Check for updates').disabled && shown(body).includes('Cannot reach the Grid') && spoken() === 'Version 0.3.0 is available', spoken());
await click(offered('Check for updates'));
const lateCheck = limits.at(-1);
grid.status = upgrade('downloading'); // meanwhile root starts an upgrade, and it ends
await poll();
check('an_upgrade_is_said_during_a_check', spoken() === 'Download the release', spoken());
grid.status = { ...idle, state: 'failed', tag: 'v0.3.0', message: 'The disk is full.', finished_at: new Date().toISOString() };
await poll();
await tooLate(lateCheck);
check('and_its_end_after_it', spoken() === 'The upgrade to 0.3.0 failed', spoken());
silent = '';
grid.status = idle;
await poll();

// --- the question before it starts ------------------------------------------------------------------
grid.storage = { empty_bytes: 5e8, first: true };
await click(offered('Upgrade to 0.3.0'));
let d = dialog();
check('says_that_space_is_given_back', shown(d).includes('First Cybertron gives back empty space'), shown(d));
check('asks_first', d && d.open && posts().every((p) => p.url !== '/api/update/apply'), posts());
check('says_it_goes_back', shown(d).includes('goes back to version 0.2.0 by itself') && shown(d).includes('the data from just before the upgrade'), shown(d));
check('careful_focus', document.activeElement === buttonOf(d, 'Not now'));
await click(buttonOf(d, 'Not now'));
check('not_now_sends_nothing', !dialog() && posts().every((p) => p.url !== '/api/update/apply'));
check('focus_after_not_now', document.activeElement === offered('Upgrade to 0.3.0'));

// without an answer nobody knows whether it has begun: the page looks, and the dialog does not stay locked
silent = 'POST /api/update/apply';
await click(offered('Upgrade to 0.3.0'));
await click(buttonOf(dialog(), 'Upgrade to 0.3.0'));
check('locked_for_a_minute', buttonOf(dialog(), 'Not now').disabled && limits.at(-1).ms === 60000, limits.at(-1).ms);
await tooLate();
check('no_answer', shown(dialog()).includes('There was no answer. The upgrade may still start') && !buttonOf(dialog(), 'Not now').disabled, shown(dialog()));
await click(buttonOf(dialog(), 'Upgrade to 0.3.0'));
grid.status = upgrade('starting');
await tooLate();
check('no_answer_but_it_began', !dialog() && text().includes('Upgrading to 0.3.0'), text());
silent = '';
grid.status = { ...idle, state: 'failed', tag: 'v0.3.0', message: 'The upgrade could not be started. Root is busy.', finished_at: new Date().toISOString() };
await poll();
check('and_then_it_did_not_begin_after_all', text().includes('Result of the upgrade') && text().includes('Root is busy.') && !text().includes('To see why') && Boolean(offered('Upgrade to 0.3.0')), text());
grid.status = idle;
await poll();
await click(offered('Upgrade to 0.3.0'));
grid.status = upgrade('preflight');
refuse = [409, 'An upgrade is already running.'];
await click(buttonOf(dialog(), 'Upgrade to 0.3.0'));
check('already_running', !dialog() && shown(body).includes('An upgrade is already running.') && text().includes('Upgrading to 0.3.0'), text());
grid.status = idle;
await poll();

grid.running = [{ id: 1, name: 'Ada', status: 'working', queued: 1 }];
await click(offered('Upgrade to 0.3.0'));
d = dialog();
check('lists_programs', shown(d).includes('One program is working:') && shown(d).includes('Ada') && shown(d).includes('1 message queued'), shown(d));
refuse = [409, 'Another release is the newest one now.'];
await click(buttonOf(d, 'Upgrade to 0.3.0'));
check('refusal_is_shown', dialog() === d && shown(d).includes('Another release is the newest one now.'), shown(d));
check('focus_after_a_refusal', document.activeElement === buttonOf(d, 'Upgrade to 0.3.0'));
check('asked_to_wait', JSON.stringify(posts().at(-1).data) === JSON.stringify({ tag: 'v0.3.0', confirm: true, running: 'wait' }), posts().at(-1));
const stop = d.all().filter((n) => n.tagName === 'INPUT').find((n) => n.value === 'stop');
stop.checked = true;
stop.fire('change');
check('stop_is_explained', shown(d).includes('Their work ends now, as with Stop.'), shown(d));
grid.running = [];
let letGo;
gate = new Promise((resolve) => { letGo = resolve; });
await click(buttonOf(d, 'Upgrade to 0.3.0'));
d.fire('cancel'); // Esc
await click(buttonOf(d, 'Not now'));
check('cannot_be_closed_while_it_is_sent', dialog() === d && buttonOf(d, 'Not now').disabled);
gate = null;
letGo();
await flush();
check('started', !dialog() && JSON.stringify(posts().at(-1).data) === JSON.stringify({ tag: 'v0.3.0', confirm: true, running: 'stop' }), posts().at(-1));

// --- progress, also while the server is away --------------------------------------------------------
check('progress', text().includes('Upgrading to 0.3.0') && text().includes('Start the updater'), text());
check('nothing_else_offered', !offered('Check for updates') && !offered('Upgrade to'));
check('it_can_still_be_switched_off', visible(toggle) && toggle.checked);
check('fast_poll', polls().length === 1 && polls()[0].ms === 2000, polls());
check('focus_after_the_start', page.contains(document.activeElement) && document.activeElement.className === 'update-part', document.activeElement.className);
grid.status = upgrade('starting', { command: 'sudo journalctl -u y' });
await poll();
check('slow_to_start', text().includes('To see what has happened so far, run this on the grid machine:') && text().includes('sudo journalctl -u y'), text());
grid.status = upgrade('installing', { lines: ['[cybertron] <b>Packages</b>'] });
await poll();
check('installer_line_is_text', text().includes('<b>Packages</b>') && !page.all().some((n) => n.tagName === 'B'), text());
check('steps_are_said', page.all().filter((n) => n.className === 'sr-only' && n.textContent === 'Done: ').length === 4 && spoken() === 'Install the new version', spoken());
silent = 'GET /api/update/status';
await poll();
check('a_poll_waits', limits.at(-1).ms === 10000 && polls().length === 0 && !text().includes('Restarting'), limits.at(-1).ms);
await tooLate();
check('a_poll_gives_up', text().includes('Restarting. This page goes on by itself.') && polls().length === 1, text());
silent = 'GET /api/update'; // the server is back, and root takes its time to say what is allowed
store.emit('resync');
await flush();
await poll();
check('and_asks_again', !text().includes('Restarting') && sent.at(-1).url === '/api/update/status', text());
const slowLook = limits.at(-2);
grid.status = upgrade('checking');
await poll();
check('the_progress_waits_for_nothing', spoken() === 'Check that the new version works' && polls()[0].ms === 2000, spoken());
silent = '';
await tooLate(slowLook);
down = true;
await poll();
check('restarting', text().includes('Restarting. This page goes on by itself.') && polls().length === 1, text());
check('restarting_is_said', spoken() === 'The server is restarting', spoken());
const realNow = Date.now;
Date.now = () => realNow() + 6 * 60 * 1000;
await poll();
check('long_gone', text().includes('has not answered for some minutes') && text().includes('journalctl') && !text().includes('Restarting.'), text());
check('long_gone_is_said', spoken() === 'The server has not answered for some minutes', spoken());
Date.now = realNow;
down = false;
grid.status = upgrade('unknown');
await poll();
check('unreadable', text().includes('how far it is cannot be read') && !text().includes('Restarting'), text());
broken = 403;
await poll();
check('a_refusal_is_no_restart', !text().includes('Restarting') && polls().length === 1, text());
down = true;
await poll();
down = false;
await poll();
check('a_refusal_ends_a_restart', !text().includes('Restarting'), text());
broken = 0;
grid.status = upgrade('checking');
await poll();
check('back_again', !text().includes('Restarting') && page.all().filter((n) => n.attrs['aria-current'] === 'step').length === 1, text());
check('not_interrupted', !text().includes('was interrupted'));
grid.status = upgrade('checking', { interrupted: true, command: 'sudo systemctl start x.service' });
await poll();
check('interrupted', text().includes('The upgrade was interrupted') && text().includes('Run this on the grid machine:') && text().includes('sudo systemctl start x.service'), text());
check('interrupted_is_not_going_on', !text().includes('the upgrade goes on') && !page.all().some((n) => n.className.includes('spinner'))
  && page.all().filter((n) => n.className.includes('is-failed')).length === 1, text());

// --- success ------------------------------------------------------------------------------------------
grid.installed = { ...grid.installed, version: '0.3.0' };
grid.last_check = { ...available, outcome: 'current' };
grid.status = { ...idle, state: 'done', tag: 'v0.3.0', version: '0.3.0', from_version: '0.2.0', installed: '0.3.0', warnings: ['Look at the clock.'], finished_at: new Date().toISOString() };
[broken, brokenUrl] = [503, '/api/update'];
await poll();
check('done_is_shown_at_once', text().includes('The upgrade to 0.3.0 is done') && !text().includes('Restarting') && polls()[0].ms === 2000, text());
[broken, brokenUrl] = [0, ''];
await poll();
check('done', text().includes('The upgrade to 0.3.0 is done') && text().includes('Look at the clock.') && text().includes('Cybertron is up to date') && polls()[0].ms === 10000, text());
await click(offered('Reload'));
check('reload', reloaded === 1);

// --- a failure that went back: same version as this page, so there is nothing to reload -----------------
grid.status = upgrade('rolling_back');
await poll();
check('going_back', text().includes('The upgrade to 0.3.0 did not work') && text().includes('Go back to 0.2.0'), text());
grid.installed = { ...grid.installed, version: '0.2.0', platform: 'lima' };
grid.status = { ...idle, state: 'rolled_back', tag: 'v0.3.0', from_version: '0.2.0', message: 'The new version did not start.', finished_at: new Date().toISOString() };
await poll();
check('rolled_back', text().includes('went back to 0.2.0') && text().includes('The new version did not start.') && text().includes('Version 0.2.0 is installed.') && !offered('Reload'), text());
check('no_command_no_hint', !text().includes('To open a shell there'), text());
const folded = () => page.all().find((n) => n.tagName === 'DETAILS');
check('no_details_no_fold', !folded());
const kept = 'The newer database is kept in /var/lib/cybertron/update/replaced. To see it: sudo ls <b>there</b>';
grid.status = { ...grid.status, details: [kept] };
await poll();
check('details_are_folded_away', folded() && !folded().open && shown(folded()).startsWith('Technical details'), text());
check('details_are_plain_text', folded()?.all().find((n) => n.tagName === 'LI')?.textContent === kept && !folded().all().some((n) => n.tagName === 'B'), text());
check('details_are_not_in_the_message', !shown(page.all().find((n) => n.className === 'update-message')).includes('/var/lib'), text());
check('a_command_in_the_details_needs_no_hint', !text().includes('To open a shell there'), text());
grid.status = { ...grid.status, state: 'rollback_failed', message: 'Run: sudo bash /opt/x.sh' };
await poll();
check('a_command_in_the_message', text().includes('To open a shell there, run this in Terminal on the Mac:'), text());
grid.installed = { ...grid.installed, platform: 'linux' };
grid.status = { ...idle, state: 'failed', tag: 'v0.3.0', message: 'The upgrade did not start.', command: 'sudo journalctl -u x', finished_at: new Date().toISOString() };
store.emit('resync');
await flush();
check('did_not_start', text().includes('The upgrade to 0.3.0 failed') && text().includes('To see why, run this on the grid machine:') && text().includes('sudo journalctl -u x'), text());

// --- waiting and its Cancel -----------------------------------------------------------------------------
grid.status = upgrade('waiting', { frozen: false, running: [{ id: 2, name: 'Bob', status: 'waiting_user', queued: 0 }], deadline: '2027-01-01T12:00:00Z', starts_in: 0 });
await poll();
check('waiting', text().includes('Upgrade to 0.3.0 is waiting') && text().includes('Bob') && text().includes('waiting for your answer'), text());
check('waiting_and_the_kill_switch', text().includes('The kill switch ends their work, so the upgrade starts then too.') && !text().includes('The server was restarted'), text());
const cancelButton = offered('Cancel the upgrade');
cancelButton.focus();
grid.status = { ...grid.status, running: [], resumed: true, starts_in: 58 };
await poll();
check('waiting_after_a_restart', text().includes('The server was restarted in the meantime') && text().includes('it starts within a minute') && !text().includes('kill switch'), text());
check('focus_stays_on_cancel', document.activeElement === cancelButton && offered('Cancel the upgrade') === cancelButton);
grid.status = { ...grid.status, starts_in: 0 };
await poll();
check('waiting_no_longer', text().includes('It starts now.'), text());
grid.status = { ...grid.status, preparing: 'space' };
await poll();
check('waiting_for_space', text().includes('giving back empty space first') && document.activeElement === cancelButton, text());
await click(cancelButton);
check('cancelled', text().includes('The upgrade to 0.3.0 was cancelled') && posts().at(-1).url === '/api/update/cancel', text());
check('focus_after_cancel', page.contains(document.activeElement) && document.activeElement.className === 'update-part', document.activeElement.className);

// --- an upgrade that this page slept through ----------------------------------------------------------------
grid.installed = { ...grid.installed, version: '0.3.0' };
grid.status = { ...idle, state: 'done', tag: 'v0.3.0', version: '0.3.0', installed: '0.3.0', finished_at: new Date().toISOString() };
await poll();
check('missed_upgrade', text().includes('The upgrade to 0.3.0 is done') && !text().includes('0.2.0') && Boolean(offered('Reload')), text());
grid.installed = { ...grid.installed, version: '0.2.0' };
await click(offered('Check for updates'));
check('the_check_is_said', spoken() === 'Version 0.3.0 is available', spoken());
grid.status = { ...idle, state: 'failed', tag: 'v0.3.0', message: 'The disk is full.', finished_at: new Date(Date.now() + 1000).toISOString() };
await poll();
check('missed_upgrade_is_said', spoken() === 'The upgrade to 0.3.0 failed', spoken());

// --- an old result goes below; leaving the tab ends the polling --------------------------------------------
view.destroy();
check('no_poll_after_leaving', polls().length === 0, polls());
const before = sent.length;
store.emit('resync');
await flush();
check('nothing_after_leaving', sent.length === before && polls().length === 0);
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
const again = buttonOf(page3, 'Try again');
await click(again);
check('load_error', Boolean(again) && buttonOf(page3, 'Try again') === again, shown(page3));
down = false;
await click(again);
check('load_again', shown(page3).includes('Installed'), shown(page3));
view3.destroy();
check('every_request_has_a_limit', sent.every((s) => s.signal instanceof AbortSignal) && limits.length === sent.length, sent.filter((s) => !s.signal));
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
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=cls.SOURCE,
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
        self.check_all(57)


class UpdateViewTests(_Harness):
    SOURCE = VIEW

    def test_all(self):
        self.check_all(108)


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
