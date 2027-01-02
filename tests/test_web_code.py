"""Tests for the Code tab in the web UI: web/js/code-model.js under Node (>= 22) when it is on the dev machine, and
source checks that always run."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
globalThis.window = globalThis;
const web = process.argv[2];
const m = await import(pathToFileURL(`${web}/js/code-model.js`).href);
const t = await import(pathToFileURL(`${web}/js/tools.js`).href);
const results = {};
const same = (name, a, b) => { results[name] = JSON.stringify(a) === JSON.stringify(b) ? true : `FAILED ${JSON.stringify(a)}`; };
const check = (name, cond) => { results[name] = cond ? true : 'FAILED'; };

// --- models ------------------------------------------------------------------------------
const model = (context_tokens, name = 'm') => ({ provider_id: 1, provider_name: 'P', model: name, context_tokens });
same('exactly_the_minimum_fits', [63999, 64000, 64001, null, 0].map((n) => m.judgeModel(model(n)).state), ['small', 'ok', 'ok', 'unknown', 'unknown']);
check('small_says_both_numbers', /32,000/.test(m.judgeModel(model(32000)).text) && /64,000/.test(m.judgeModel(model(32000)).text));
check('small_says_pick_another', /pick another model/i.test(m.judgeModel(model(32000)).text));
check('unknown_says_so', /does not know/.test(m.judgeModel(model(null)).text));
same('no_model', m.judgeModel(null).state, 'none');
same('server_sets_the_minimum', m.judgeModel(model(64000), 100000).state, 'small');
const groups = m.groupModels([model(null, 'a'), model(1000, 'b'), model(200000, 'c')]);
same('groups', [groups.ok, groups.unknown, groups.small].map((g) => g.map((o) => o.model)), [['c'], ['a'], ['b']]);

// --- paths ----------------------------------------------------------------------------------
same('join', [m.joinPath('.', 'a'), m.joinPath('', 'a'), m.joinPath('a/b', 'c')], ['a', 'a', 'a/b/c']);
same('shown', [m.shownPath('code/a.py', 'code'), m.shownPath('codex/a.py', 'code'), m.shownPath('a.py', '.')], ['a.py', '~/codex/a.py', 'a.py']);
same('parents', m.parents('a/b/c.txt'), ['a', 'a/b']);
same('folders_first', m.sortEntries([{ name: 'b', type: 'file' }, { name: 'z', type: 'dir' }, { name: 'a', type: 'file' }]).map((e) => e.name), ['z', 'a', 'b']);

// --- diffs -------------------------------------------------------------------------------------
const rows = m.diffRows({ hunks: [{ old: 4, new: 4, lines: [[' ', 'x'], ['-', 'a'], ['+', 'b'], ['+', 'c'], [' ', 'y']] }] });
same('diff_numbers', rows.map((r) => [r.kind, r.old, r.now]), [['gap', null, null], ['same', 4, 4], ['del', 5, null], ['add', null, 5], ['add', null, 6], ['same', 6, 7]]);
same('diff_from_line_one', m.diffRows({ hunks: [{ old: 1, new: 1, lines: [['+', 'a']] }] }).map((r) => r.kind), ['add']);
same('no_diff', m.diffRows(null), []);

// --- the messages of a session -----------------------------------------------------------------------
const msg = (id, content = '', extra = {}) => ({ id, session_id: 1, role: 'assistant', kind: 'text', content, reasoning: '', streaming: false, tool: null, ...extra });
{
  const th = m.createThread();
  th.expect();
  th.message(msg(3, 'late'));              // while the page is on its way
  th.page([msg(1, 'a'), msg(2, 'b')], true);
  same('events_during_loading_count', th.list.map((x) => x.id), [1, 2, 3]);
  check('more', th.more);
  th.before([msg(0, 'older')], false);
  same('older_in_front', th.list.map((x) => x.id), [0, 1, 2, 3]);
  th.page([msg(2, 'b2'), msg(3, 'c')], true);
  same('reload_keeps_older', [th.list.map((x) => x.id), th.more, th.get(2).content], [[0, 1, 2, 3], false, 'b2']);
  th.page([msg(50, 'far')], true);
  same('a_gap_replaces_everything', [th.list.map((x) => x.id), th.more], [[50], true]);
}
{
  const th = m.createThread();
  th.page([], false);
  th.message(msg(1, '', { streaming: true }));
  const d = (offset, text, field = 'content') => th.delta({ message_id: 1, field, offset, text });
  check('delta_joins', d(0, 'Hel') && d(3, 'lo') && th.get(1).content === 'Hello');
  check('delta_twice', d(3, 'lo') && th.get(1).content === 'Hello');
  check('delta_gap_is_told', d(9, 'x') === false && th.get(1).content === 'Hello');
  check('delta_reasoning', d(0, 'hm', 'reasoning') && th.get(1).reasoning === 'hm');
  check('delta_unknown_message', th.delta({ message_id: 7, field: 'content', offset: 0, text: 'x' }) === false);
  th.message(msg(1, '', { streaming: true }));
  check('a_repeat_does_not_go_back', th.get(1).content === 'Hello');
  th.message(msg(1, 'Hello.'));
  check('the_end_counts', th.get(1).content === 'Hello.' && !th.get(1).streaming);
}

// --- the editor's parts ---------------------------------------------------------------------------------
const e = await import(pathToFileURL(`${web}/js/code-editor.js`).href);
const s = await import(pathToFileURL(`${web}/js/code-syntax.js`).href);
same('ends', ['a\nb', 'a\r\nb\r\n', 'a\r\nb\n', 'a\rb', 'a'].map(e.splitEnds), [{ text: 'a\nb', crlf: false }, { text: 'a\nb\n', crlf: true }, null, null, { text: 'a', crlf: false }]);
same('indent', ['a\n\tb', 'a\n  b', 'a\n    b', 'a', '/* a\n   b */\n  c\n    d'].map(e.indentOf), ['\t', '  ', '    ', '    ', '  ']);
same('finds', [e.findAll('aXa xA', 'x'), e.findAll('aaa', 'aa'), e.findAll('a', ''), e.findAll('\u0130 x X', 'X')], [[1, 4], [0], [], [4]]);
const colour = (name, ...lines) => { let state = ''; return lines.map((line) => { const r = s.colourLine(s.languageOf(name), line, state); state = r.state; check(`adds_up_${line}`, r.parts.map((p) => p[1]).join('') === line); return r.parts.filter((p) => p[0]).map((p) => p.join(':')); }); };
same('colours_js', colour('a.js', 'const a = "x\\"//" // no', '/* a', 'b */ return 12', '`t', '\\` u` if'), [['word:const', 'text:"x\\"//"', 'comment:// no'], ['comment:/* a'], ['comment:b */', 'word:return', 'number:12'], ['text:`t'], ['text:\\` u`', 'word:if']]);
const q3 = '"'.repeat(3);
same('colours_py', colour('a.py', `def f(): ${q3}a`, 'if', `${q3} # x`), [['word:def', `text:${q3}a`], ['text:if'], [`text:${q3}`, 'comment:# x']]);
same('colours_sh', colour('x.sh', 'echo a#b $# # c', 'if true'), [['comment:# c'], ['word:if']]);
same('no_language', [s.languageOf('a.unknown'), s.languageOf('constructor'), s.languageOf('x.constructor')], [null, null, null]);
{
  const slow = Date.now();
  for (const line of ['"'.repeat(4000), '\\'.repeat(4000), '<'.repeat(4000), '/*'.repeat(2000), '`\\'.repeat(2000)]) for (const name of ['a.js', 'a.html', 'a.py']) s.colourLine(s.languageOf(name), line);
  check('no_slow_lines', Date.now() - slow < 1000);
}

// --- words ------------------------------------------------------------------------------------------
same('asker', m.askerText({ title: 'Fix', model: 'big', provider: 'Cloud' }), '“Fix” · big (Cloud)');
same('asker_none', m.askerText(null), '');
check('status', m.statusLine({ status: 'idle' }) === null && m.statusLine({ status: 'working', status_detail: 'run_command make' }).text.includes('make'));
same('active', ['idle', 'error', 'working', 'paused', 'waiting_approval'].map((status) => m.isActive({ status })), [false, false, true, true, true]);
same('counts', [m.shortCount(0), m.shortCount(1234), m.shortCount(45678), m.shortCount(2500000)], ['0', '1.2k', '46k', '2.5M']);
check('rule_problem', m.rulesProblem([{ pattern: 'a' }, { pattern: ' ' }]).startsWith('Rule 2') && m.rulesProblem([]) === '');
same('tools', ['code_run_command', 'code_edit_file'].map((n) => [t.toolLabel(n), t.toolIcon(n)]), [['COMMAND', 'terminal'], ['EDIT', 'edit']]);
same('only_for_rules', [t.toolLabel('code_model_call'), t.toolIcon('code_model_call'), t.toolSummary('code_model_call', { model: 'big' }), t.toolSummary('code_todo', { task: 'a  b' })], ['GO ON', 'brain', 'big', 'a b']);
same('tool_summary', [t.toolSummary('code_run_command', { command: 'make  test' }), t.toolSummary('code_search', { pattern: 'x', path: 'src' })], ['make test', 'x in src']);
same('chat_tools_are_as_before', [t.toolLabel('shell_exec'), t.toolIcon('shell_exec'), t.toolLabel('constructor')], ['SHELL EXEC', 'terminal', 'CONSTRUCTOR']);
console.log(JSON.stringify(results));
"""


# The whole tab with a stand-in for the browser's DOM: no layout, but every element, event and request is the real one.
VIEW = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
class TextNode { constructor(text) { this.text = text; this.parentNode = null; } get textContent() { return this.text; } get data() { return this.text; } appendData(more) { this.text += more; } }
class El {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), className: '', childNodes: [], attrs: {}, listeners: {}, dataset: {}, style: {}, parentNode: null,
      hidden: false, disabled: false, checked: false, open: false, value: '', type: '', title: '', id: '', tabIndex: -1, scrollTop: 0, scrollLeft: 0, scrollHeight: 0, clientHeight: 0,
      placeholder: '', name: '', rows: 0, spellcheck: true, autocomplete: '' });
    const names = () => new Set(this.className.split(/\s+/).filter(Boolean));
    const put = (set) => { this.className = [...set].join(' '); };
    Object.assign(this, { offsetWidth: 0, clientWidth: 0, selectionStart: 0, selectionEnd: 0 });
    this.classList = { add: (c) => put(names().add(c)), remove: (c) => { const s = names(); s.delete(c); put(s); }, contains: (c) => names().has(c),
      toggle: (c, on) => { const s = names(); if (on) s.add(c); else s.delete(c); put(s); } };
  }
  get firstChild() { return this.childNodes[0] || null; }
  get children() { return this.childNodes.filter((n) => n instanceof El); }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(''); }
  set textContent(text) { this.childNodes = text === '' ? [] : [new TextNode(String(text))]; }
  setAttribute(k, v) { this.attrs[k] = v; if (k === 'class') this.className = v; }
  removeAttribute(k) { delete this.attrs[k]; }
  insertBefore(node, next) {
    if (node.parentNode) node.parentNode.removeChild(node);
    node.parentNode = this;
    const at = next ? this.childNodes.indexOf(next) : -1;
    if (at === -1) this.childNodes.push(node); else this.childNodes.splice(at, 0, node);
  }
  append(...kids) { for (const kid of kids) this.insertBefore(typeof kid === 'string' ? new TextNode(kid) : kid, null); }
  replaceWith(node) { this.parentNode.insertBefore(node, this); this.remove(); }
  removeChild(node) { this.childNodes = this.childNodes.filter((n) => n !== node); node.parentNode = null; return node; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  contains(node) { return node === this || this.childNodes.some((n) => n === node || (n instanceof El && n.contains(node))); }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  fire(type, extra = {}) { for (const fn of this.listeners[type] || []) fn({ type, target: this, currentTarget: this, preventDefault() {}, ...extra }); }
  setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }
  setRangeText(text, a, b) { this.value = this.value.slice(0, a) + text + this.value.slice(b); this.selectionStart = this.selectionEnd = a + text.length; }
  focus() { document.activeElement = this; } select() {} scrollIntoView() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  matches(sel) {
    return sel.split(',').some((s) => {
      const part = /^([a-z]*)(?:\.([\w-]+))?(?:\[data-([a-z]+)(?:="([^"]*)")?\])?$/.exec(s.trim());
      return part && (!part[1] || this.tagName === part[1].toUpperCase()) && (!part[2] || this.classList.contains(part[2]))
        && (!part[3] || (part[4] === undefined ? part[3] in this.dataset : this.dataset[part[3]] === part[4]));
    });
  }
  querySelectorAll(sel) { return this.all().filter((n) => n.matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
globalThis.Node = class { static [Symbol.hasInstance](x) { return x instanceof El || x instanceof TextNode; } };
const body = new El('body');
globalThis.document = { body, activeElement: body, createElement: (t) => new El(t), createElementNS: (_, t) => new El(t), createTextNode: (t) => new TextNode(t),
  createDocumentFragment: () => new El('fragment'), getElementById: () => null, querySelectorAll: () => [], addEventListener() {} };
globalThis.window = globalThis;
const onWindow = new Map();
globalThis.addEventListener = (type, fn) => onWindow.set(type, fn);
globalThis.removeEventListener = (type) => onWindow.delete(type);
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
globalThis.cancelAnimationFrame = (id) => clearTimeout(id);
const wait = async (ms = 0) => { for (let i = 0; i < 12; i += 1) await new Promise((r) => setTimeout(r, i ? 0 : ms)); };

const option = (provider_id, provider_name, context_tokens, model = 'm') => ({ provider_id, provider_name, protocol: 'openai', model, context_tokens, assumed: false, fits: null, is_default: provider_id === 1 });
const small = option(1, 'Small', 32000), large = option(2, 'Large', 200000), mystery = option(3, 'Mystery', null);
const session = (id, extra = {}) => ({ id, program_id: 1, title: `S${id}`, folder: 'code', mode: 'build', provider_id: 2, model: 'm', status: 'idle', status_detail: '', todos: [],
  prompt_tokens: 0, completion_tokens: 0, created_at: '2027-01-01T00:00:00Z', updated_at: `2027-01-01T00:00:0${id}Z`, ...extra });
const msg = (id, extra) => ({ id, session_id: 1, role: 'assistant', kind: 'text', content: '', reasoning: '', tool: null, streaming: false, created_at: '2027-01-01T00:00:00Z', ...extra });
const overview = { sessions: [], models: [small, large, mystery], default: small, min_context_tokens: 64000, default_folder: 'code', rules: [], heavy_coding: false };
let disk = { path: 'code/a.py', text: 'one\n<b>two</b>\n', size: 15, binary: false, truncated: false, version: 'v1' };
const page = { session: session(1), messages: [], more: false, changes: [] };
const sent = [];
const replies = {
  'GET /api/programs/1/code': () => overview,
  'GET /api/programs/1/files': () => ({ path: '/home/x', home: '/home/x', entries: [{ name: 'a.py', type: 'file', size: 3 }, { name: 'src', type: 'dir' }] }),
  'GET /api/programs/1/code/file': () => disk,
  'PUT /api/programs/1/code/file': (data) => (data.version === disk.version ? (disk = { ...disk, text: data.text, version: `${disk.version}+` }, { path: data.path, version: disk.version, size: data.text.length })
    : { status: 409, body: { error: 'changed', code: 'changed' } }),
  'PUT /api/programs/1/code/settings': (data) => data,
  'POST /api/programs/1/code/sessions': () => ({ session: session(1) }),
  'GET /api/programs/1/code/sessions/1': () => page,
  'PUT /api/programs/1/code/sessions/1': (data) => ({ session: session(1, data) }),
  'GET /api/programs/1/code/sessions/1/diff': () => ({ path: 'code/a.py', status: 'changed', known: true, hunks: [{ old: 1, new: 1, lines: [['-', 'x'], ['+', '<i>y</i>']] }], added: 1, removed: 1, cut: false }),
  'POST /api/programs/1/code/sessions/1/messages': () => ({ ok: true }),
  'PUT /api/programs/1/code/rules': (data) => ({ rules: data.rules }),
  'POST /api/approvals/5': () => ({ ok: true }),
};
globalThis.fetch = async (url, init) => {
  const key = `${init.method} ${url.split('?')[0]}`;
  const data = init.body ? JSON.parse(init.body) : undefined;
  sent.push([key, data]);
  const reply = await replies[key]?.(data);
  const failed = typeof reply?.status === 'number';
  const status = failed ? reply.status : reply ? 200 : 404;
  return new Response(JSON.stringify(failed ? reply.body : reply || { error: `nothing at ${key}` }), { status, headers: { 'Content-Type': 'application/json' } });
};
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);
const store = await mod('store.js');
const { mountCode } = await mod('views/code.js');
store.state.programs.set(1, { id: 1, name: 'Tester', approval_mode: 'auto', status: 'idle' });

const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${detail}`; };
const find = (root, tag, text) => root.all().find((n) => n.tagName === tag && n.textContent.trim() === text);
const label = (root, text) => root.all().find((n) => n.attrs['aria-label'] === text);
const dialog = () => body.children.filter((n) => n.tagName === 'DIALOG').at(-1);
const posted = (key) => sent.filter(([k]) => k === key).map(([, d]) => d);
const box = new El('div');
let settingsOpened = '';
let went = null;
const view = mountCode(box, 1, { openSettings: (tab) => { settingsOpened = tab; }, navigate: (route) => { went = route; } });
await wait();
check('off_says_where', box.textContent.includes('It is off.') && label(box, 'New session').hidden && box.all().find((n) => n.tagName === 'FORM').hidden, box.textContent);
find(box, 'BUTTON', 'Open the program’s settings').fire('click');
check('off_leads_to_the_settings', went?.tab === 'settings' && went.programId === 1);
store.applyEvent('code.settings', { program_id: 2, heavy_coding: true });
check('of_another_program', box.textContent.includes('It is off.'));
store.applyEvent('code.settings', { program_id: 1, heavy_coding: true });
overview.heavy_coding = true;
check('start', box.textContent.includes('Before anything leaves Cybertron, it asks you.'), box.textContent);

// --- a new session: the default model is too small ---
find(box, 'BUTTON', 'New session').fire('click');
find(box, 'BUTTON', 'New session').fire('click');
await wait();
check('one_dialog_for_two_clicks', body.children.filter((n) => n.tagName === 'DIALOG').length === 1);
const start = () => find(dialog(), 'BUTTON', 'Start session');
const radio = (n) => dialog().all().filter((e) => e.type === 'radio').find((e) => e.value === `${n}:m`);
check('small_warns', dialog().textContent.includes('This model is too small for coding') && start().disabled);
check('fitting_ones_first', dialog().textContent.indexOf('Large') < dialog().textContent.indexOf('Small ·'));
radio(3).fire('change');
check('unknown_asks', dialog().textContent.includes('Is this model big enough?') && start().disabled);
const accept = dialog().all().find((e) => e.type === 'checkbox');
accept.checked = true; accept.fire('change');
check('unknown_accepted', !start().disabled);
radio(2).fire('change');
check('large_is_quiet', !start().disabled && !dialog().textContent.includes('big enough?'));
start().fire('click');
await wait();
check('created', JSON.stringify(posted('POST /api/programs/1/code/sessions')) === JSON.stringify([{ folder: 'code', mode: 'build', provider_id: 2, model: 'm', accept_unknown_context: false }]), JSON.stringify(sent));
check('dialog_closed', !dialog() && box.textContent.includes('The agent works in ~/code.'));

// --- send, stream, cards ---
const input = box.all().find((n) => n.tagName === 'TEXTAREA');
input.value = 'do it';
input.fire('keydown', { key: 'Enter' });
await wait();
check('sent', posted('POST /api/programs/1/code/sessions/1/messages')[0]?.text === 'do it' && input.value === '');
store.applyEvent('code.message', { program_id: 1, message: msg(1, { role: 'user', content: 'do <b>it</b>' }) });
store.applyEvent('code.message', { program_id: 1, message: msg(2, { streaming: true }) });
store.applyEvent('code.delta', { program_id: 1, session_id: 1, message_id: 2, field: 'content', text: 'Working', offset: 0 });
store.applyEvent('code.message', { program_id: 2, message: msg(9, { content: 'of another program' }) });
await wait();
check('streamed', box.textContent.includes('Working') && box.textContent.includes('do <b>it</b>') && !box.textContent.includes('another program'));
const args = { command: 'git push', reason: 'To share it' };
const code = { session_id: 1, message_id: 3, title: 'S1', model: 'm', provider: 'Large', reason: 'git push sends commits to another server.', outside: true, always: false, resource: 'git push' };
const approval = { id: 5, program_id: 1, tool: 'code_run_command', args, status: 'pending', code };
store.applyEvent('approval.created', { approval });
const card = (tool) => store.applyEvent('code.message', { program_id: 1, message: msg(3, { role: 'tool', kind: 'tool', tool: { name: 'run_command', args, result: '', approval_id: 5, reason: code.reason, ...tool } }) });
card({ status: 'awaiting_approval', outside: true, always: false });
const text = box.textContent;
check('card_says_who_what_why', ['Tester wants to run this command, outside the sandbox', 'm (Large)', 'git push', 'sends commits to another server', 'To share it'].every((t) => text.includes(t)), text);
check('says_the_reason_once', text.split('The agent says').length === 2, text);
approval.code.later = ['~/.bashrc', '~/code/<i>x</i>'];
approval.code.addresses = ['url.https://<b>.example/.insteadof = https://example.com/'];
approval.code.cut = true;
approval.code.lost = true;
approval.code.unseen = 'U+202E';
store.applyEvent('approval.created', { approval });
check('card_lists_what_changed', ['~/.bashrc', '~/code/<i>x</i>', 'changed since you were last asked', 'U+202E', 'url.https://<b>.example/', 'Only a part of this is shown', 'lost track of an earlier command'].every((t) => box.textContent.includes(t)), box.textContent);
check('no_always_for_outside', find(box, 'BUTTON', 'Approve') && find(box, 'BUTTON', 'Deny') && !find(box, 'BUTTON', 'Always allow'));
find(box, 'BUTTON', 'Approve').fire('click');
await wait();
check('approved', JSON.stringify(posted('POST /api/approvals/5')) === '[{"decision":"approve","always":false}]');
store.applyEvent('approval.resolved', { approval: { id: 5 } });
card({ status: 'awaiting_approval', outside: false, always: true });
check('always_for_inside', Boolean(find(box, 'BUTTON', 'Always allow')));
card({ status: 'cancelled', outside: true, result: 'Stopped.' });
check('not_called_approved', !box.textContent.includes('You approved'));
card({ status: 'cancelled', outside: true, approved: true, result: 'Stopped.' });
check('stopped_after_approval', box.textContent.includes('may have run in part'));
card({ status: 'ok', outside: true, approved: true, result: 'pushed', exit_code: 0 });
check('card_done', !find(box, 'BUTTON', 'Approve') && box.textContent.includes('pushed') && box.textContent.includes('It ran with network access'));

// --- text that grows keeps its elements, and a reload keeps what has not changed ---
store.applyEvent('code.message', { program_id: 1, message: msg(4, { streaming: true, reasoning: 'I think' }) });
const thinking = () => box.all().find((n) => n.className === 'thinking-text');
const first = thinking();
store.applyEvent('code.delta', { program_id: 1, session_id: 1, message_id: 4, field: 'reasoning', text: ' more', offset: 7 });
await wait();
check('thinking_grows_in_place', thinking() === first && first.textContent === 'I think more', first.textContent);
const pushed = box.all().find((n) => n.tagName === 'DETAILS' && n.textContent.includes('pushed'));
pushed.open = true;
page.messages = [msg(2, { content: 'Working' }), msg(3, { role: 'tool', kind: 'tool', tool: { name: 'run_command', args, result: 'pushed', approval_id: 5, reason: code.reason, status: 'ok', outside: true, approved: true, exit_code: 0 } }), msg(5, { content: 'New one' })];
store.emit('resync');
await wait(20);
check('reload_keeps_cards', box.contains(pushed) && pushed.open && !box.contains(first) && box.textContent.includes('New one'));
card({ name: 'edit_file', args: { path: 'a.py', old: 'x', new: 'y', replace_all: true }, status: 'awaiting_approval', always: true });
check('every_occurrence', box.textContent.includes('Replace every occurrence of'));
check('always_says_all_files', find(box, 'BUTTON', 'Always allow all file changes') && !find(box, 'BUTTON', 'Always allow'));
card({ name: 'write_file', args: { path: 'a.py', content: 'x\n'.repeat(1499) }, status: 'awaiting_approval' });
check('long_text_says_so', box.textContent.includes('1,500 lines, 2,998 characters. Scroll'), box.textContent);

// --- the list of sessions while one works ---
find(box, 'BUTTON', 'S1').fire('click');
const openOne = dialog().all().find((n) => n.className === 'code-history-open');
openOne.focus();
store.applyEvent('code.session', { program_id: 1, session: session(1, { status_detail: 'thinking' }) });
check('history_row_stays', dialog().contains(openOne));
store.applyEvent('code.session', { program_id: 1, session: session(1, { status: 'working' }) });
check('history_focus_stays', !dialog().contains(openOne) && dialog().contains(document.activeElement) && document.activeElement.className === 'code-history-open');
dialog().all().find((n) => n.className === 'code-history-open').fire('click');
await wait();
store.applyEvent('code.session', { program_id: 1, session: session(1) });

// --- a model that no longer fits: the text is kept and sent after the change ---
replies['POST /api/programs/1/code/sessions/1/messages'] = () => ({ status: 409, body: { error: 'm can read 16,000 tokens', code: 'context_too_small' } });
input.value = 'more';
input.fire('keydown', { key: 'Enter' });
await wait();
check('send_opens_the_models', dialog()?.textContent.includes('16,000') && input.value === 'more');
replies['POST /api/programs/1/code/sessions/1/messages'] = () => ({ ok: true });
replies['PUT /api/programs/1/code/sessions/1'] = (data) => ({ session: session(1, data) });
find(dialog(), 'BUTTON', 'Use this model').fire('click');
await wait();
check('sent_after_the_change', posted('POST /api/programs/1/code/sessions/1/messages').at(-1)?.text === 'more' && input.value === '');

// --- files and changes ---
page.changes = [{ path: 'code/a.py', status: 'changed', updated_at: '' }];
store.applyEvent('code.changes', { program_id: 1, session_id: 1 });
await wait(500);
const file = box.all().find((n) => n.dataset.path === 'code/a.py');
check('tree_marks_changes', file?.textContent.includes('Changed'), box.textContent);
file.fire('click');
await wait();
const area = () => box.all().find((n) => n.className === 'ce-area');
const type = (text) => { area().value = text; area().fire('input'); };
const save = () => label(box, 'Contents of a.py').parentNode.parentNode.parentNode.fire('keydown', { key: 's', ctrlKey: true });
const saveBtn = () => find(box, 'BUTTON', 'Save');
await wait();
check('file_is_in_the_editor', area()?.value === 'one\n<b>two</b>\n' && saveBtn().disabled && box.textContent.includes('<b>two</b>'), box.textContent);
type('mine\n');
check('not_saved_is_shown', !saveBtn().disabled && box.textContent.includes('● a.py'));
let held = '';
onWindow.get('beforeunload')({ preventDefault() { held = 'asked'; } });
check('the_window_asks', held === 'asked');
const leave = view.canLeave();
await wait();
check('leaving_asks', dialog().textContent.includes('Discard your changes to a.py?'));
find(dialog(), 'BUTTON', 'Keep editing').fire('click');
check('stays', await leave === false && area().value === 'mine\n');
save();
await wait();
check('saved', disk.text === 'mine\n' && disk.version === 'v1+' && saveBtn().disabled && !box.textContent.includes('● a.py') && await view.canLeave() === true);
// The agent changes it: a clean editor follows, a dirty one is not touched.
disk = { ...disk, text: 'agent 1\n', version: 'v2' };
store.applyEvent('code.changes', { program_id: 1, session_id: 1 });
await wait(500);
check('clean_follows', area().value === 'agent 1\n' && saveBtn().disabled, area().value);
type('mine again\n');
disk = { ...disk, text: 'agent 2\n', version: 'v3' };
store.applyEvent('code.changes', { program_id: 1, session_id: 1 });
await wait(500);
check('dirty_is_told', area().value === 'mine again\n' && box.textContent.includes('changed meanwhile, by the agent'));
saveBtn().fire('click');
await wait();
check('conflict_asks', dialog()?.textContent.includes('This file was changed meanwhile') && disk.text === 'agent 2\n');
find(dialog(), 'BUTTON', 'Keep editing').fire('click');
await wait();
check('conflict_keeps', area().value === 'mine again\n' && !saveBtn().disabled && disk.text === 'agent 2\n');
saveBtn().fire('click');
await wait();
find(dialog(), 'BUTTON', 'Save mine').fire('click');
await wait();
check('conflict_mine', disk.text === 'mine again\n' && saveBtn().disabled && !box.textContent.includes('changed meanwhile'));
type('once more\n');
disk = { ...disk, text: 'agent 3\r\nx\r\n', version: 'v4' };
saveBtn().fire('click');
await wait();
find(dialog(), 'BUTTON', 'Load theirs').fire('click');
await wait();
check('conflict_theirs', area().value === 'agent 3\nx\n' && saveBtn().disabled, area().value);
type('agent 4\nx\n');
save();
await wait();
check('line_ends_stay', disk.text === 'agent 4\r\nx\r\n', JSON.stringify(disk.text));
find(box, 'BUTTON', 'Changes').fire('click');
await wait();
check('editor_waits_behind_the_diff', !area());
check('diff_is_text', box.textContent.includes('<i>y</i>') && box.textContent.includes('+1 −1'), box.textContent);

find(box, 'BUTTON', 'File').fire('click');
await wait();
check('and_comes_back', area()?.value === 'agent 4\nx\n');

// --- between a question and its answer ---
const FILE = 'GET /api/programs/1/code/file', PUT = 'PUT /api/programs/1/code/file';
const [getFile, putFile] = [replies[FILE], replies[PUT]];
const changed = async () => { store.applyEvent('code.changes', { program_id: 1, session_id: 1 }); await wait(500); };
const later = () => { const out = {}; out.promise = new Promise((resolve) => { out.answer = resolve; }); return out; };
const row = () => box.all().find((n) => n.dataset.path === 'code/a.py');
// The agent deletes the file while the user is writing in it.
type('precious\n');
page.changes = [{ path: 'code/a.py', status: 'deleted', updated_at: '' }];
replies[FILE] = () => ({ status: 404, body: { error: 'no' } });
await changed();
check('deleted_keeps_the_text', area()?.value === 'precious\n' && box.textContent.includes('was deleted meanwhile'), box.textContent);
find(box, 'BUTTON', 'Changes').fire('click');
await wait();
check('deleted_diff', !area() && box.textContent.includes('<i>y</i>'));
find(box, 'BUTTON', 'File').fire('click');
await wait();
check('deleted_back_to_the_text', area()?.value === 'precious\n' && !saveBtn().disabled);
saveBtn().focus();
save();
await wait();
check('deleted_saved_again', disk.text === 'precious\r\n' && saveBtn().disabled && document.activeElement === area(), JSON.stringify(disk));
await changed();
check('deleted_shows_what_it_was', !area() && box.textContent.includes('<i>y</i>'), box.textContent);
// It is there again, and the list of the session still says deleted.
replies[FILE] = getFile;
row().fire('click');
await wait();
check('there_again_opens', area()?.value === 'precious\n', box.textContent);
// An answer from before a save comes after it.
const slow = later();
const old = { ...disk };
replies[FILE] = () => slow.promise;
label(box, 'Refresh the files').fire('click');
await wait();
type('newer\n');
save();
await wait();
slow.answer(old);
await wait();
check('late_answer_is_dropped', area().value === 'newer\n' && saveBtn().disabled && !box.textContent.includes('changed meanwhile'), area().value);
replies[FILE] = getFile;
// A save that fails after the file was left does not touch what is open then.
const refused = later();
replies[PUT] = () => refused.promise;
type('left\n');
save();
await wait();
label(box, 'Close this file').fire('click');
await wait();
find(dialog(), 'BUTTON', 'Discard').fire('click');
await wait();
row().fire('click');
await wait();
type('another\n');
refused.answer({ status: 409, body: { error: 'changed', code: 'changed' } });
await wait();
check('left_file_asks_nothing', !dialog() && area().value === 'another\n', dialog()?.textContent);
// Typed while a new file is made.
const making = later();
replies[PUT] = () => making.promise;
label(box, 'New file').fire('click');
await wait();
find(dialog(), 'BUTTON', 'Discard').fire('click');
await wait();
const nameBox = dialog().all().find((n) => n.tagName === 'INPUT');
nameBox.value = 'b.py'; nameBox.fire('input');
find(dialog(), 'BUTTON', 'Create').fire('click');
dialog()?.all().find((n) => n.tagName === 'FORM')?.fire('submit');
await wait();
type('typed meanwhile\n');
making.answer({ path: 'code/b.py', version: 'n1', size: 0 });
await wait();
check('new_file_asks_again', dialog()?.textContent.includes('Discard your changes to a.py?') && area().value === 'typed meanwhile\n', String(dialog()?.textContent));
find(dialog(), 'BUTTON', 'Keep editing').fire('click');
await wait();
check('new_file_keeps', area().value === 'typed meanwhile\n');
replies[PUT] = putFile;
save();
await wait();
page.changes = [{ path: 'code/a.py', status: 'changed', updated_at: '' }];
await changed();

disk = { ...disk, text: 'a\r\nb\n', version: 'v5' };
label(box, 'Refresh the files').fire('click');
await wait();
check('mixed_ends_are_only_read', !area() && box.textContent.includes('mixes different kinds of line ends'), box.textContent);

// --- plan mode, steps, rules ---
const pressed = () => ['Build', 'Plan'].map((t) => find(box, 'BUTTON', t).attrs['aria-pressed']).join();
const putSession = replies['PUT /api/programs/1/code/sessions/1'];
replies['PUT /api/programs/1/code/sessions/1'] = () => ({ status: 500, body: { error: 'no' } });
const planBtn = find(box, 'BUTTON', 'Plan');
planBtn.fire('click');
check('plan_shown_at_once', pressed() === 'false,true');
await wait();
check('failed_plan_is_taken_back', pressed() === 'true,false', pressed());
replies['PUT /api/programs/1/code/sessions/1'] = putSession;
find(box, 'BUTTON', 'Plan').fire('click');
await wait();
check('plan', posted('PUT /api/programs/1/code/sessions/1').at(-1)?.mode === 'plan' && pressed() === 'false,true' && find(box, 'BUTTON', 'Plan') === planBtn);
check('names_where_words_are_hidden', label(box, 'New session') && label(box, 'Rules'));
store.applyEvent('code.session', { program_id: 1, session: session(1, { status: 'working', status_detail: 'thinking', todos: [{ text: 'first', status: 'done' }, { text: 'second', status: 'doing' }] }) });
check('steps', box.textContent.includes('Steps: 1 of 2 done') && box.textContent.includes('Thinking…') && !find(box, 'BUTTON', 'Stop').hidden);
find(box, 'BUTTON', 'Rules').fire('click');
await wait();
check('rules_say_the_mode', dialog().textContent.includes('run without asking') && dialog().textContent.includes('always asks'));
find(dialog(), 'BUTTON', 'Add a rule').fire('click');
find(dialog(), 'BUTTON', 'Save rules').fire('click');
await wait();
check('empty_rule_is_told', dialog()?.textContent.includes('Rule 1 is empty'));
const pattern = label(dialog(), 'Rule 1: which commands or files');
pattern.value = 'npm run *'; pattern.fire('input');
find(dialog(), 'BUTTON', 'Save rules').fire('click');
await wait();
check('rule_saved', JSON.stringify(posted('PUT /api/programs/1/code/rules').at(-1)) === '{"rules":[{"action":"shell","pattern":"npm run *","effect":"ask"}],"was":[]}' && !dialog());

{
  // A card that an admin rule wants: what it is about, the rule in its own words, and no "Always allow".
  const { renderCodeMessage } = await mod('code-view.js');
  const ctx = { program: { id: 1, name: 'Tester' }, session: { folder: 'code', model: 'big' }, openFile() {}, approval: () => null };
  const draw = (name, args) => renderCodeMessage({ id: 90, role: 'tool', kind: 'tool', tool: { name, args, status: 'awaiting_approval', approval_id: 9, always: false, rule: { text: 'Your rule: <b>ask me</b>' } } }, ctx);
  const line = (el) => el.all().filter((n) => n.className === 'approval-rule').map((n) => n.textContent).join('|');
  const go = draw('model_call', { model: 'big' });
  check('rule_card_words', go.textContent.includes('Tester wants to go on with this coding session') && line(go) === 'Your rule: <b>ask me</b>', go.textContent);
  check('rule_card_no_always', find(go, 'BUTTON', 'Approve') && !find(go, 'BUTTON', 'Always allow'));
  check('rule_card_steps', draw('todo', { task: '[doing] one' }).textContent.includes('wants to write down these steps') && draw('explore', { task: 'look' }).textContent.includes('send a helper'));
}
store.applyEvent('code.settings', { program_id: 1, heavy_coding: false });
check('off_while_open', box.textContent.includes('Heavy coding is off') && box.all().find((n) => n.tagName === 'FORM').hidden);
store.applyEvent('code.settings', { program_id: 1, heavy_coding: true });

// --- the switch in the settings ---
{
  const { heavyCodingCard } = await mod('code-switch.js');
  const subs = store.scope();
  overview.heavy_coding = false;
  const card2 = heavyCodingCard(1, subs, () => 'Tester');
  await wait();
  const input2 = card2.all().find((n) => n.type === 'checkbox');
  const why = card2.all().find((n) => n.textContent.startsWith('This program has a coding role'));
  check('no_role_no_word', why.hidden);
  overview.coding_role = true;
  const card3 = heavyCodingCard(1, subs, () => 'Tester');
  await wait();
  check('role_is_told', !card3.all().find((n) => n.textContent.startsWith('This program has a coding role')).hidden);
  check('switch_is_off', !input2.checked && !input2.disabled && card2.textContent.includes('Off: the coding agent does not run'));
  const info = label(card2, 'What is Heavy coding?');
  const about = card2.all().find((n) => n.id === info.attrs['aria-controls']);
  check('info_is_closed', about.hidden && info.attrs['aria-expanded'] === 'false');
  info.fire('click');
  check('info_opens', !about.hidden && info.attrs['aria-expanded'] === 'true' && about.textContent.includes('works on its own'));
  const before = sent.length;
  input2.checked = true; input2.fire('change');
  await wait();
  check('switch_asks_first', dialog()?.textContent.includes('Turn on Heavy coding?') && !input2.checked && sent.length === before);
  find(dialog(), 'BUTTON', 'Cancel').fire('click');
  await wait();
  check('switch_cancelled', !input2.checked && sent.length === before);
  input2.checked = true; input2.fire('change');
  await wait();
  find(dialog(), 'BUTTON', 'Turn on').fire('click');
  await wait();
  check('switched_on', input2.checked && JSON.stringify(posted('PUT /api/programs/1/code/settings')) === '[{"heavy_coding":true}]');
  input2.checked = false; input2.fire('change');
  await wait();
  check('off_without_a_question', !dialog() && !input2.checked && posted('PUT /api/programs/1/code/settings').length === 2);
  subs.dispose();
  overview.heavy_coding = true;
}

// --- the session goes, the tab goes ---
store.applyEvent('code.session_deleted', { program_id: 1, session_id: 1 });
await wait();
check('deleted', box.textContent.includes('Coding agent') && find(box, 'BUTTON', 'New session'));
view.destroy();
store.applyEvent('code.session', { program_id: 1, session: session(1) });
check('destroyed', box.children.length === 0);
console.log(JSON.stringify(results));
process.exit(0);
"""


def source(name: str) -> str:
    return (WEB / "js" / name).read_text(encoding="utf-8")


class CodeModelTests(unittest.TestCase):
    def test_behaviour(self):
        self.run_script(HARNESS)

    def test_the_tab_from_start_to_end(self):
        self.run_script(VIEW)

    def run_script(self, script):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30).stdout
        if int(re.match(r"v(\d+)", version).group(1)) < 22:
            self.skipTest("needs node 22 or later")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=script, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        results = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertGreater(len(results), 20)
        self.assertEqual({k: v for k, v in results.items() if v is not True}, {})


class CodeTabSourceTests(unittest.TestCase):
    def test_line_height_is_the_same_in_both_places(self):
        editor, css = source("code-editor.js"), (WEB / "css/code.css").read_text(encoding="utf-8")
        line, pad = (re.search(r"const %s = (\d+);" % name, editor).group(1) for name in ("LINE", "PAD"))
        self.assertIn("font: 12px/%spx var(--mono)" % line, css)
        self.assertIn("padding: %spx var(--s3); background: none" % pad, css)

    def test_the_tab_is_next_to_the_others_and_they_stay(self):
        ids = re.findall(r"\{ id: '(\w+)', label: '\w+', mount:", source("views/program.js"))
        self.assertEqual(ids, ["chat", "brain", "resources", "routines", "files", "code", "timeline", "snapshots", "settings"])

    def test_same_minimum_as_the_server(self):
        from cybertron.code_agent import MIN_CONTEXT
        self.assertIn("export const MIN_CONTEXT = %d;" % MIN_CONTEXT, source("code-model.js"))

    def test_outside_actions_offer_no_always_allow(self):
        approvals = source("approvals.js")
        self.assertIn("mayKeep && !rule && canAlways !== false && alwaysOffered(origin) && !isGpuTool(toolName) ? button(ALWAYS_LABEL[toolName] || 'Always allow'", approvals)
        self.assertIn("approval.code ? { always: Boolean(approval.code.always) } : approval.rule, approval.can_always", approvals)
        self.assertIn("approvalActions(tool.approval_id, `code_${tool.name}`, null, { always: Boolean(tool.always) })", source("code-view.js"))

    def test_the_chat_still_offers_it(self):
        self.assertIn("approvalActions(tool.approval_id, tool.name, message.origin, tool.rule, tool.can_always)", source("views/chat.js"))

    def test_every_tool_of_the_server_has_a_name(self):
        from cybertron.code_tools import TOOLS
        for tool in TOOLS:
            self.assertIn("code_%s: [" % tool["function"]["name"], source("tools.js"))

    def test_the_stylesheet_is_loaded(self):
        self.assertIn('href="/css/code.css"', (WEB / "index.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
