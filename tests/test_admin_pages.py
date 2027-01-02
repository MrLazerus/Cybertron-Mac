"""The admin pages against the real server: every page is built in a small stand-in for a browser, every button on
it is pressed, and no page may show an error, a raw value or nothing at all. It does not replace a look in a browser."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER
from admin_runtime_support import RuntimeCase, tool_call
from test_web_messages import _node

WEB = Path(__file__).resolve().parent.parent / "web"

LOGIC = r"""
import { pathToFileURL } from 'node:url';
const load = (name) => import(pathToFileURL(`${process.argv[2]}/js/admin/${name}.js`).href);
const t = await load('triggers');
const s = await load('scorecards');
const out = {};
const is = (name, got, want) => { out[name] = JSON.stringify(got) === JSON.stringify(want) ? true : { got, want }; };
for (const text of ['every 30m', 'every 4h', '0 9 * * *', '5 18 * * 1-5', '30 7 * * 0', '0 9 1 * *', 'every 2h']) is(`round trip ${text}`, t.scheduleText(t.scheduleChoice(text)), text);
const line = (schedule) => t.describe({ kind: 'schedule', config: { schedule } });
is('schedules', [line('every 30m'), line('5 18 * * 1-5'), line('30 7 * * 0'), line('0 9 1 * *')],
  ['Every 30 minutes', 'Monday to Friday at 18:05', 'Every Sunday at 07:30', 'On the schedule 0 9 1 * *']);
is('sources', [t.describe({ kind: 'email', config: { user: 'me@example.com', sender: 'ann', subject: '' } }), t.describe({ kind: 'folder', config: { path: '~/Inbox' } })],
  ['When an email arrives for me@example.com, from ann', 'When a new file is in ~/Inbox']);
is('share', [s.share(null), s.share({ count: 0 }), s.share({ count: 8, right: 6, percent: 75, low: 41, high: 93 })],
  ['Not tested', 'Not tested', '75% (6 of 8 right, so between 41% and 93%)']);
is('price', s.estimate({ questions: 10, perQuestion: { in: 900, out: 100 }, price: { in: 10, out: 50 } }), '10 questions, about 10,000 tokens, about $0.14.');
is('no price', s.estimate({ questions: 10, perQuestion: { in: 900, out: 100 }, price: null }).includes('added to your bill'), true);
const test = (at, right, status = 'done') => ({ ended_at: at, status, kinds: { coding: { right, count: 4 }, tools: { right: 4, count: 4 }, writing: { right: 0, count: 0 } } });
const tests = [test('c', 2), test('b', 0, 'stopped'), test('a', 1)];
is('history', [s.historyPoints(tests, 'coding'), s.historyPoints(tests, ''), s.historyPoints(tests, 'writing')],
  [[{ at: 'a', percent: 25 }, { at: 'c', percent: 50 }], [{ at: 'a', percent: 63 }, { at: 'c', percent: 75 }], []]);
console.log(JSON.stringify(out));
"""

DOM = r"""
import { pathToFileURL } from 'node:url';
const [, , web, base, program] = process.argv;
class TextNode { constructor(text) { this.text = text; this.parentNode = null; } get textContent() { return this.text; } }
class El {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), className: '', childNodes: [], attrs: {}, listeners: {}, dataset: {}, parentNode: null, hidden: false, disabled: false,
      checked: false, open: false, id: '', title: '', type: '', name: '', tabIndex: -1, scrollTop: 0, scrollLeft: 0, scrollHeight: 0, clientHeight: 0, style: { setProperty() {} } });
    this.value = '';
    const names = () => new Set(this.className.split(/\s+/).filter(Boolean));
    const put = (set) => { this.className = [...set].join(' '); };
    this.classList = { add: (c) => put(names().add(c)), remove: (c) => { const s = names(); s.delete(c); put(s); }, contains: (c) => names().has(c),
      toggle: (c, on = !names().has(c)) => { const s = names(); if (on) s.add(c); else s.delete(c); put(s); } };
  }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes.at(-1) || null; }
  get firstElementChild() { return this.children[0] || null; }
  get children() { return this.childNodes.filter((n) => n instanceof El); }
  get options() { return this.all().filter((n) => n.tagName === 'OPTION'); }
  get selectedOptions() { return this.options.filter((o) => o.value === this.value); }
  get isConnected() { return document.body.contains(this); }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(''); }
  set textContent(text) { this.childNodes = text === '' ? [] : [new TextNode(String(text))]; }
  set innerHTML(x) { throw new Error('innerHTML is not allowed'); }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'class') this.className = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  hasAttribute(k) { return k in this.attrs; }
  removeAttribute(k) { delete this.attrs[k]; }
  append(...kids) {
    for (const kid of kids) {
      const node = kid instanceof Node ? kid : new TextNode(String(kid));
      if (node.parentNode) node.parentNode.removeChild(node);
      node.parentNode = this;
      this.childNodes.push(node);
      if (this.tagName === 'SELECT' && this.options.length === 1) this.value = this.options[0].value;
    }
  }
  appendChild(node) { this.append(node); return node; }
  insertBefore(node, ref) {
    if (node.parentNode) node.parentNode.removeChild(node);
    node.parentNode = this;
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    this.childNodes.splice(i < 0 ? this.childNodes.length : i, 0, node);
    return node;
  }
  prepend(...kids) { const first = this.firstChild; for (const k of kids) this.insertBefore(k, first); }
  replaceChildren(...kids) { for (const k of [...this.childNodes]) this.removeChild(k); this.append(...kids); }
  removeChild(node) { this.childNodes = this.childNodes.filter((n) => n !== node); node.parentNode = null; return node; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  contains(node) { for (let n = node; n; n = n.parentNode) if (n === this) return true; return false; }
  matches(selector) {
    return selector.split(',').some((one) => {
      const m = /^([a-z]*)((?:[.#][\w-]+)*)((?:\[[^\]]+\])*)$/.exec(one.trim());
      if (!m) throw new Error(`this stand-in does not know the selector ${selector}`);
      if (m[1] && this.tagName !== m[1].toUpperCase()) return false;
      if (!(m[2].match(/[.#][\w-]+/g) || []).every((p) => (p[0] === '#' ? this.id === p.slice(1) : this.classList.contains(p.slice(1))))) return false;
      return (m[3].match(/\[[^\]]+\]/g) || []).every((p) => {
        const [k, v] = p.slice(1, -1).split('=');
        const got = this.attrs[k] ?? this[k];
        return v === undefined ? got != null && got !== false : String(got) === v.replace(/"/g, '');
      });
    });
  }
  closest(selector) { let n = this; while (n && !n.matches(selector)) n = n.parentNode; return n; }
  querySelectorAll(selector) { return this.all().filter((n) => selector.split(',').some((one) => n.matches(one.trim().split(' ').at(-1)))); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn); }
  fire(type) { for (const fn of this.listeners[type] || []) fn({ type, target: this, currentTarget: this, key: '', preventDefault() {}, stopPropagation() {} }); }
  getBoundingClientRect() { return { left: 0, top: 0, width: 640, height: 180 }; }
  focus() { document.activeElement = this; }
  blur() {}
  click() { this.fire('click'); }
  select() {}
  scrollIntoView() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
}
globalThis.Node = class { static [Symbol.hasInstance](x) { return x instanceof El || x instanceof TextNode; } };
const body = new El('body');
globalThis.document = {
  body, activeElement: body, documentElement: new El('html'), visibilityState: 'visible',
  createElement: (t) => new El(t), createElementNS: (_, t) => new El(t), createTextNode: (t) => new TextNode(t),
  getElementById: (id) => body.all().find((n) => n.id === id) || null,
  querySelector: (s) => body.querySelector(s), querySelectorAll: (s) => body.querySelectorAll(s), addEventListener() {}, removeEventListener() {},
};
globalThis.window = globalThis;
globalThis.location = { hash: '', pathname: '/', href: base, origin: base, hostname: '127.0.0.1', protocol: 'http:', reload() {} };
globalThis.addEventListener ||= () => {};
globalThis.removeEventListener ||= () => {};
globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);

const problems = [];
process.on('unhandledRejection', (e) => problems.push(`rejected: ${e && e.stack}`));
process.on('uncaughtException', (e) => problems.push(`thrown: ${e && e.stack}`));
const report = {};
const finish = () => process.stdout.write(JSON.stringify({ problems, report }), () => process.exit(0));
process.on('beforeExit', finish);
const realFetch = fetch;
let waiting = 0;
globalThis.fetch = async (path, init = {}) => {
  waiting += 1;
  try {
    const res = await realFetch(new URL(path, base), { method: init.method, headers: init.headers, body: init.body, signal: init.signal });
    const text = await res.text();
    if (res.status === 404 || res.status >= 500) problems.push(`${init.method || 'GET'} ${path} -> ${res.status} ${text.slice(0, 200)}`);
    return new Response(res.status === 204 ? null : text, { status: res.status, headers: { 'Content-Type': res.headers.get('Content-Type') || '' } });
  } finally {
    waiting -= 1;
  }
};
const settle = async () => {
  for (let calm = 0; calm < 4;) {
    await new Promise((r) => setTimeout(r, 5));
    calm = waiting ? 0 : calm + 1;
  }
};

const mod = (name) => import(pathToFileURL(`${web}/js/${name}.js`).href);
const store = await mod('store');
store.applySnapshot(await (await realFetch(new URL('/api/state', base))).json());
store.setProviders((await (await realFetch(new URL('/api/providers', base))).json()).providers);
const pages = {
  recorder: 'mountRecorder', rules: 'mountRules', snapshots: 'mountSnapshots', scorecards: 'mountScorecards',
  triggers: 'mountTriggers', machines: 'mountMachines', phones: 'mountPhones', suggestions: 'mountSuggestions',
};
const views = [];
for (const [file, name] of Object.entries(pages)) views.push([file, (await mod(`admin/${file}`))[name]]);
const recorder = await mod('admin/recorder');
const snapshots = await mod('admin/snapshots');
views.push(['timeline', (c) => recorder.mountProgramTimeline(c, Number(program))]);
views.push(['program snapshots', (c) => snapshots.mountProgramSnapshots(c, Number(program))]);

const BAD = /undefined|\bNaN\b|\[object|\bnull\b|Reading…|Try again/;
const visible = (n) => { for (let x = n; x; x = x.parentNode) if (x.hidden) return false; return true; };
const buttons = (root) => root.all().filter((n) => n.tagName === 'BUTTON' && !n.disabled && visible(n));
const nameOf = (b) => b.attrs['aria-label'] || b.textContent;
function check(where) {
  const text = body.textContent;
  const found = BAD.exec(text);
  if (found) problems.push(`${where} shows ${found[0]}: ${text.slice(Math.max(0, found.index - 80), found.index + 80)}`);
  const all = body.all();
  for (const n of all) {
    if (!['INPUT', 'SELECT', 'TEXTAREA'].includes(n.tagName) || !visible(n)) continue;
    const named = n.attrs['aria-label'] || n.attrs['aria-labelledby'] || n.closest('label') || (n.id && all.some((l) => l.attrs.for === n.id));
    if (!named) problems.push(`${where}: a field without a name (${n.type || n.tagName} ${n.className})`);
  }
  for (const b of buttons(body)) if (!nameOf(b).trim()) problems.push(`${where}: a button without a name (${b.className})`);
}
for (const [name, mount] of views) {
  const open = async () => {
    const root = new El('div');
    body.append(root);
    const view = mount(root);
    await settle();
    return { root, close() { view.destroy(); body.replaceChildren(); } };
  };
  let page = await open();
  check(name);
  const count = buttons(page.root).length;
  report[name] = { text: page.root.textContent, buttons: buttons(page.root).map(nameOf), info: page.root.all().filter((n) => 'aria-expanded' in n.attrs).length, dialogs: [] };
  for (let i = 0; i < count; i += 1) {
    const press = buttons(page.root)[i];
    if (press) {
      press.fire('click');
      await settle();
      check(`${name}, after "${nameOf(press)}"`);
      const dialog = body.children.find((n) => n.tagName === 'DIALOG' && n.open);
      if (dialog) {
        report[name].dialogs.push(dialog.textContent.slice(0, 300));
        dialog.fire('cancel');
        await settle();
      }
    }
    page.close();
    page = await open();
  }
  // every switch: on with a yes in its dialog, then off again, which may never ask anything
  const switches = () => page.root.all().filter((n) => n.type === 'checkbox' && !n.disabled && visible(n));
  report[name].switches = switches().length;
  for (let i = 0; i < report[name].switches; i += 1) {
    for (const wanted of [true, false]) {
      const box = switches()[i];
      if (!box || box.checked === wanted) continue;
      box.checked = wanted;
      box.fire('change');
      await settle();
      const dialog = body.children.find((n) => n.tagName === 'DIALOG' && n.open);
      if (dialog && !wanted) problems.push(`${name}: switching off asks "${dialog.textContent.slice(0, 200)}"`);
      if (dialog) buttons(dialog).at(-1).fire('click');
      await settle();
      check(`${name}, switch ${i + 1} ${wanted ? 'on' : 'off'}`);
    }
    page.close();
    page = await open();
  }
  page.close();
}
finish();
"""


@unittest.skipUnless(_node(), "needs Node 22 or newer")
class LogicTests(unittest.TestCase):
    def test_schedules_scores_and_prices_in_words(self):
        done = subprocess.run([_node(), *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=LOGIC, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        for name, result in json.loads(done.stdout).items():
            with self.subTest(name):
                self.assertIs(result, True, result)


class TogetherWithTeamsTests(unittest.TestCase):
    def test_the_audit_filter_lists_every_group_the_admin_features_write(self):
        settings = (WEB / "js" / "views" / "settings.js").read_text(encoding="utf-8")
        listed = set(re.findall(r"\['([a-z]+)', '", settings.split("const AUDIT_ACTIONS = [", 1)[1].split("\n];", 1)[0]))
        written = set()
        for path in (WEB.parent / "server" / "cybertron" / "admin").glob("*.py"):
            written |= set(re.findall(r"\.log\([^\n]*?\"([a-z]+)\.[a-z_]+", path.read_text(encoding="utf-8")))
        self.assertLessEqual({"recorder", "syslog", "snapshots", "rules", "scorecards", "triggers", "machines", "devices", "suggestions"}, written)
        self.assertEqual(written - listed, set())

    def test_pages_listen_to_what_the_store_sends(self):
        store = "".join((WEB / "js" / name).read_text(encoding="utf-8") for name in ("store.js", "app.js"))
        for path in (WEB / "js" / "admin").glob("*.js"):
            for topic in re.findall(r"live\.on\('([\w.-]+)'", path.read_text(encoding="utf-8")):
                with self.subTest(path.name, topic=topic):
                    self.assertTrue(topic.startswith("admin.") or "emit('%s'" % topic in store or "case '%s':\n      emit(type" % topic in store)

    def test_always_allow_only_when_no_rule_no_origin_and_no_gpu_job_is_against_it(self):
        approvals = (WEB / "js" / "approvals.js").read_text(encoding="utf-8")
        self.assertIn("mayKeep && !rule && canAlways !== false && alwaysOffered(origin) && !isGpuTool(toolName) ? button(", approvals)
        self.assertIn("approval.code ? { always: Boolean(approval.code.always) } : approval.rule, approval.can_always)", approvals)
        chat = (WEB / "js" / "views" / "chat.js").read_text(encoding="utf-8")
        self.assertIn("approvalActions(tool.approval_id, tool.name, message.origin, tool.rule, tool.can_always)", chat)


@unittest.skipUnless(_node(), "needs Node 22 or newer")
class PageTests(RuntimeCase):
    async def walk(self):
        proc = await asyncio.create_subprocess_exec(
            _node(), *NODE_FILTER, "--input-type=module", "-", str(WEB), str(self.client.make_url("/")), str(self.pid),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(DOM.encode()), 240)
        self.assertEqual(proc.returncode, 0, err.decode()[-3000:])
        seen = json.loads(out)
        self.assertEqual(seen["problems"], [], "\n".join(seen["problems"]))
        return seen["report"]

    async def test_every_page_opens_without_data(self):
        report = await self.walk()
        self.assertEqual(len(report), 10)
        for name, page in report.items():
            with self.subTest(name):
                self.assertGreater(len(page["text"]), 60)

    async def test_every_page_and_button_works_with_data(self):
        self.grid.put("scout", "/home/program-scout/notes.txt", b"one")
        await self.say("Read the notes", tool_call("file_read", {"path": "notes.txt"}), "Done.")
        await self.quiet()
        await self.call("POST", "/api/admin/rules", {"text": "Never delete anything outside Projects"})
        await self.call("POST", "/api/admin/triggers", {"kind": "folder", "name": "Mine", "task": "Sort it.", "program_id": self.pid,
                                                        "config": {"path": "~/Inbox"}}, expect=201)
        report = await self.walk()
        self.assertIn("Scout", report["recorder"]["text"])
        self.assertIn("Never delete anything outside Projects", report["rules"]["text"])
        self.assertIn("When a new file is in ~/Inbox", report["triggers"]["text"])
        for name in ("recorder", "rules", "scorecards", "snapshots", "triggers", "machines", "phones", "suggestions"):
            with self.subTest(name):
                self.assertGreater(report[name]["info"], 0, "no information button")


if __name__ == "__main__":
    unittest.main()
