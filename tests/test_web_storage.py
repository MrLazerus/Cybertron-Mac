"""Settings > Storage (SPEC section 5): web/js/storage-texts.js, web/js/info.js and web/js/views/storage.js.

Both parts run under Node >= 22 (skipped otherwise), the view with the small fake DOM of test_web_updates.py, a fake
server and timers that the test fires itself. Layout, real focus and the keyboard need a real browser.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from test_web_static import strip_js_comments
from test_web_updates import VIEW as UPDATES_VIEW
from test_web_updates import _Harness

WEB = Path(__file__).resolve().parent.parent / "web"

DATA = r"""
const MB = 1e6;
const person = (id, name, more = {}) => ({ id, slug: name.toLowerCase(), name, text: 2 * MB, details: 30 * MB, details_count: 400, pictures: 50 * MB,
  pictures_count: 120, attached: 5 * MB, attached_count: 1, mind: 1 * MB, approvals: 0, brain: 1 * MB, imports: 0,
  home: { home: 90 * MB, browser: 60 * MB, inbox: 10 * MB, temp: 10 * MB, more: false }, ...more });
const fresh = () => ({
  database: { bytes: 400 * MB, free_bytes: 200 * MB, wal_bytes: 0, converted: true, mode: 'steps', worth_it: true },
  disk: { free_bytes: 40e9, total_bytes: 64e9 }, copies: { previous_bytes: 300 * MB, replaced_bytes: 0 },
  measured: { at: new Date().toISOString(), programs: [person(1, 'Ada'), person(2, 'Ben')], shared_brain: 3 * MB, homes_error: '' },
  measuring: false, measure_error: '', settings: { auto: true, limit: false, limit_mb: 100 }, job: null, owed: 0, results: [],
  cannot: { measure: '', cleanup: '', limit: '', compact: '' },
});
"""

TEXTS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const m = await import(pathToFileURL(`${web}/js/storage-texts.js`).href);
const { size } = await import(pathToFileURL(`${web}/js/dom.js`).href);
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${JSON.stringify(detail)}`; };
""" + DATA + r"""
for (const [n, text] of [[0, '0 B'], [999, '999 B'], [1500, '2 KB'], [999499, '999 KB'], [999500, '1 MB'], [1250000, '1.3 MB'], [21.5e9, '21.5 GB'], [40e9, '40 GB'], [150.4e6, '150 MB'], [5e12, '5 TB'], [null, '0 B']]) {
  check(`size_${n}`, size(n) === text, size(n));
}
check('names', m.names(['A']) === 'A' && m.names(['A', 'B', 'C']) === 'A, B and C' && m.names([]) === '');

// every switch has its three parts
for (const converted of [true, false]) {
  for (const [key, info] of Object.entries(m.toggleInfo(converted))) {
    check(`info_${key}_${converted}`, ['name', 'does', 'changes', 'undo'].every((part) => info[part].length > 5), info);
  }
}
check('first_press_is_explained', m.toggleInfo(false).auto.changes.includes(`only after you have pressed "${m.GIVE_BACK}" once`) && !m.toggleInfo(true).auto.changes.includes('once'));

// what there is
const s = fresh();
let row = m.programRow(s.measured.programs[0]);
check('row', JSON.stringify(row.cells) === JSON.stringify(['33 MB', '50 MB', '5 MB', '100 MB', '189 MB']), row.cells);
check('parts', row.parts.find(([n]) => n === 'Pictures you attached')[1] === '1 picture' && row.parts.find(([n]) => n === 'Home folder: everything else')[1] === '30 MB', row.parts);
row = m.programRow(person(3, 'Cy', { home: null }));
check('home_not_measured', row.cells[3] === 'not measured' && row.cells[4] === 'more than 89 MB', row.cells);
row = m.programRow(person(3, 'Cy', { home: { ...person(3, 'Cy').home, more: true } }));
check('home_not_to_its_end', row.cells[3] === 'more than 100 MB' && row.cells[4].startsWith('more than'), row.cells);
check('summary', m.summary(s) === "Cybertron's data uses about 905 MB. 40 GB are free on Cybertron's disk.", m.summary(s));
check('summary_before_measuring', m.summary({ ...s, measured: null }).startsWith("Cybertron's main data file takes 400 MB."), m.summary({ ...s, measured: null }));
check('the_old_copy', m.restRows(s).some(([n, v, note]) => n.includes('before the last upgrade') && v === '300 MB' && note === 'It is replaced at the next upgrade.'), m.restRows(s));
check('empty', m.emptySpace(s).includes('About 200 MB of the 400 MB'), m.emptySpace(s));
check('empty_little', m.emptySpace({ database: { ...s.database, free_bytes: 5 * MB, worth_it: false } }).includes('That is little'));
check('empty_nothing', m.emptySpace({ database: { ...s.database, free_bytes: 0, worth_it: false } }) === 'There is no empty space to give back.');

// a job
const job = { id: 1, kind: 'cleanup', mode: '', phase: 'removing', automatic: false, done: 30, total: 100, seconds: 5, stoppable: true, stopping: false };
let t = m.jobText(job);
check('job', t.percent === 30 && t.stoppable && t.say.endsWith('25 %'), t);
check('job_quarters', m.jobText({ ...job, done: 49 }).say === t.say && m.jobText({ ...job, done: 50 }).say !== t.say);
t = m.jobText({ ...job, phase: 'copying', seconds: 125 });
check('copying', t.percent === null && t.text.includes('nothing can be changed') && t.text.includes('2 minutes'), t);
check('stopping', !m.jobText({ ...job, stopping: true }).stoppable);

// results: each outcome says that nothing was lost
const compact = { id: 1, kind: 'compact', automatic: false, mode: 'full', outcome: 'done', bytes_before: 400 * MB, bytes_after: 200 * MB, freed: 200 * MB, seconds: 9 };
const blocks = (...list) => m.resultBlocks({ ...s, results: list });
let b = blocks(compact);
check('compacted', b[0].kind === 'ok' && b[0].lines[0].includes('200 MB were given back') && b[0].lines[0].includes('From now on'), b);
for (const outcome of ['stopped', 'busy', 'upgrade', 'write', 'time', 'space', 'reader', 'failed', 'zzz']) {
  b = blocks({ ...compact, outcome, freed: 0 });
  check(`ended_${outcome}`, b[0].title && b[0].title !== 'Done' && b[0].lines[0].includes('Nothing you stored was lost.'), b);
}
check('finish_is_not_shown', blocks({ ...compact, mode: 'finish' }).length === 0);
const none = { count: 0, bytes: 0 };
const clean = { id: 2, kind: 'cleanup', outcome: 'done', removed: { details: { count: 3, bytes: 9 }, pictures: { count: 1, bytes: 9 }, attached: none }, freed: 20 * MB, programs: 1, skipped: [], compact: false, next: 'stays', reason: '' };
b = blocks(clean);
check('cleaned', b[0].lines[0] === 'Removed: 1 picture from tool steps and the details of 3 tool steps. About 20 MB is no longer in use.' && b[0].lines[1].includes(m.GIVE_BACK), b);
b = blocks({ ...clean, skipped: ['Ada', 'Ben'], next: 'not_now', reason: 'Ada is working.' });
check('skipped_and_named', b[0].lines.some((l) => l.startsWith('Ada and Ben have unfinished work') && l.endsWith('Clean up again when they have finished.')) && b[0].lines.some((l) => l.includes('not given back to the disk: Ada is working.')), b);
b = blocks({ ...clean, kind: 'limit', skipped: ['Ada'] });
check('skipped_by_the_limit', b[0].lines.some((l) => l.includes('The limit applies to it from the next tool steps on.')), b);
check('the_limit_removes_no_pictures', !m.jobText({ ...job, kind: 'limit' }).title.includes('pictures'));
b = blocks({ ...clean, next: 'full' }, { ...compact, id: 3 });
check('no_now_after_it_is_over', b.length === 2 && !b[0].lines.join().includes('is now tidying'), b);
b = blocks({ ...clean, outcome: 'changed', removed: { details: none, pictures: none, attached: none } });
check('changed', b[0].title === 'Done in part' && b[0].lines[0] === 'Nothing was removed.', b);

// questions
const plan = { plan: 'x', kind: 'cleanup', choice: { details: 90, pictures: 30, attached: 365 }, totals: { details: { count: 2, bytes: 1 }, pictures: { count: 1, bytes: 1 }, attached: none }, bytes: 7 * MB, programs: [{ id: 1, name: 'Ada', busy: true }] };
let q = m.cleanupQuestion(plan, true, { ...s, database: { ...s.database, converted: false } });
check('question', q.title === 'Remove these for good?' && q.points.length === 2 && q.points[0].startsWith('1 picture from tool steps older than 30 days') && q.text.includes('This cannot be undone.') && q.busy.startsWith('Ada has unfinished work') && q.after.includes('a few minutes'), q);
q = m.cleanupQuestion({ ...plan, totals: { details: none, pictures: none, attached: none } }, false, s);
check('question_of_nothing', q.title === 'Nothing to remove' && !q.points.length && !q.after, q);
q = m.limitQuestion({ ...plan, choice: { limit_mb: 50 } });
check('limit_question', q.title.includes('50 MB') && q.now.includes('2 old tool steps of Ada') && q.later.includes('without asking again') && q.text.includes('cannot be brought back') && q.busy.endsWith('while they go on working.'), q);
check('limit_question_of_nothing', m.limitQuestion({ ...plan, choice: { limit_mb: 50 }, totals: { details: none, pictures: none, attached: none }, programs: [] }).now.includes('nothing is removed'));
console.log(JSON.stringify(results));
"""

VIEW = UPDATES_VIEW.split("// --- a server ---")[0] + DATA + r"""
El.prototype.querySelector = function find(selector) { return this.all().find((n) => n.classList.contains(selector.slice(1))) || null; };
const sent = [];
let grid = fresh();
let refuse = null; // [status, body] for the next request that is not a GET
let down = false;
let cut = false; // the next answer to a POST has no end
let slow = null; // the next poll gets what this resolves with
AbortSignal.timeout = () => new AbortController().signal;
const plan = (body) => ({ plan: 'p1', kind: body.limit_mb ? 'limit' : 'cleanup', choice: body.limit_mb ? body : body.days, bytes: 7e6,
  totals: { details: { count: 2, bytes: 1 }, pictures: { count: 0, bytes: 0 }, attached: { count: 0, bytes: 0 } }, programs: [{ id: 1, name: 'Ada', busy: false }] });
const work = (kind, more = {}) => ({ id: 7, kind, mode: '', phase: 'removing', automatic: false, done: 1, total: 4, seconds: 1, stoppable: true, stopping: false, ...more });
globalThis.fetch = async (url, init = {}) => {
  const method = init.method || 'GET';
  const data = init.body ? JSON.parse(init.body) : null;
  sent.push({ url: String(url), method, data });
  if (down) throw new TypeError('no connection');
  const answer = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
  if (method === 'GET' && slow) { const waiting = slow; slow = null; return new Response(await waiting, { status: 200, headers: { 'Content-Type': 'application/json' } }); }
  if (method === 'POST' && cut) { cut = false; return new Response('{"data', { status: 202, headers: { 'Content-Type': 'application/json' } }); }
  if (method !== 'GET' && refuse) { const [status, more] = refuse; refuse = null; return answer(more, status); }
  switch (`${method} ${url}`) {
    case 'GET /api/storage': return answer(grid);
    case 'PUT /api/storage/settings': Object.assign(grid.settings, data); return answer(grid);
    case 'POST /api/storage/measure': grid.measuring = true; return answer(grid, 202);
    case 'POST /api/storage/preview': return answer(plan(data));
    case 'POST /api/storage/cleanup': grid.job = work('cleanup'); return answer(grid, 202);
    case 'POST /api/storage/limit': Object.assign(grid.settings, { limit: true, limit_mb: 100 }); return answer(grid, 202);
    case 'POST /api/storage/compact': grid.job = work('compact', { phase: 'copying' }); return answer(grid, 202);
    case 'POST /api/storage/stop': grid.job.stopping = true; return answer(grid);
    default: return answer({ error: `no route ${method} ${url}` }, 404);
  }
};
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${JSON.stringify(detail)}`; };
const store = await mod('store.js');
const { mountStorage } = await mod('views/storage.js');
store.applySnapshot({ version: '0.2.0', auth: 'none', programs: [{ id: 1, name: 'Ada', slug: 'ada', status: 'idle' }, { id: 2, name: '<b>Ben</b>', slug: 'ben', status: 'idle' }] });
const shown = (node) => (node.hidden ? '' : node.childNodes.map((n) => (n instanceof El ? shown(n) : n.textContent)).join(' '));
const page = new El('div');
body.append(page);
const text = () => shown(page);
const buttonOf = (node, label) => node.all().find((n) => n.tagName === 'BUTTON' && shown(n).includes(label));
const click = async (node) => { if (!node.disabled) node.fire('click'); await flush(); };
const dialog = () => body.children.find((n) => n.tagName === 'DIALOG');
const spoken = () => page.all().find((n) => n.attrs.role === 'status').textContent;
const changes = () => sent.filter((s) => s.method !== 'GET');
const next = async () => { const [id, t] = [...timers].find(([, x]) => x.ms === 1000 || x.ms === 10000) || []; timers.delete(id); t?.fn(); await flush(); };
const waits = () => [...timers.values()].filter((t) => t.ms === 1000 || t.ms === 10000).map((t) => t.ms);
const tick = async (box, on = true) => { box.checked = on; box.fire('change'); await flush(); };
const boxes = (node) => node.all().filter((n) => n.tagName === 'INPUT');

// --- measured by itself once, only when that was never done -----------------------------------------
grid.measured = null;
const view = mountStorage(page);
await flush();
check('measures_once', changes().length === 1 && changes()[0].url === '/api/storage/measure' && text().includes('Measuring…'), changes());
check('quick_while_it_measures', String(waits()) === '1000', waits());
grid.measuring = false; // ended by a compaction
await next();
check('makes_up_for_an_ended_measurement', changes().length === 2 && text().includes('Measuring…'), changes());
sent.pop();
sent.splice(sent.findIndex((s) => s.method === 'POST'), 1);
sent.push({ url: '/api/storage/measure', method: 'POST' });
grid = fresh();
grid.measured.programs[1].name = '<b>Ben</b>';
await next();
check('table', text().includes('Ada') && text().includes('189 MB') && String(waits()) === '10000', text());
check('names_are_text', text().includes('<b>Ben</b>') && !page.all().some((n) => n.tagName === 'B'));
await next();
check('not_again', changes().length === 1, changes());

// --- a program's parts stay open over a poll ----------------------------------------------------------
const name = buttonOf(page, 'Ada');
const parts = page.all().find((n) => n.id === name.attrs['aria-controls']);
await click(name);
name.focus();
grid.measured.programs[0].pictures = 70e6;
await next();
check('row_stays_open', name.attrs['aria-expanded'] === 'true' && !parts.hidden && page.contains(name) && document.activeElement === name && text().includes('70 MB'), text());

// --- the information buttons -------------------------------------------------------------------------------
const infos = page.all().filter((n) => n.tagName === 'BUTTON' && n.className === 'info-btn');
const switches = boxes(page).filter((n) => n.attrs.role === 'switch');
check('every_switch_has_one', infos.length === 2 && switches.length === 2);
for (const [n, btn] of infos.entries()) {
  const panel = page.all().find((x) => x.id === btn.attrs['aria-controls']);
  check(`info_closed_${n}`, panel.hidden && btn.attrs['aria-expanded'] === 'false' && btn.attrs['aria-label'].startsWith('About: ') && btn.type === 'button');
  await click(btn);
  await next();
  check(`info_open_${n}`, !panel.hidden && btn.attrs['aria-expanded'] === 'true' && ['What it does', 'What it changes', 'How to undo it'].every((part) => shown(panel).includes(part)), shown(panel));
  let up = btn.parentNode;
  while (up && up.tagName !== 'LABEL') up = up.parentNode;
  check(`info_not_in_the_label_${n}`, !up);
  await click(btn);
  check(`info_closes_${n}`, panel.hidden);
}
check('info_changes_nothing', changes().length === 1, changes());

// --- the automatic switch ------------------------------------------------------------------------------------
const [auto, limit] = switches;
check('on_by_default', auto.checked && !limit.checked);
await tick(auto, false);
check('auto_off', JSON.stringify(changes().at(-1).data) === '{"auto":false}' && !auto.checked);
refuse = [500, { error: 'No.' }];
await tick(auto, true);
check('a_refusal_puts_it_back', !auto.checked && spoken() === 'Not changed. No.', spoken());
await tick(auto, true);

// --- not converted yet: a notice with the one button, and a question before the long run ------------------------
grid.database.converted = false;
grid.database.mode = 'full';
await next();
check('notice', text().includes('Cybertron does not give empty space back by itself yet') && text().includes('Press "Give back empty space now" once'), text());
const give = buttonOf(page, 'Give back empty space now');
await click(give);
check('asks_before_the_long_run', shown(dialog()).includes('nothing can be changed') && document.activeElement === buttonOf(dialog(), 'Cancel'), shown(dialog()));
await click(buttonOf(dialog(), 'Cancel'));
grid.cannot.compact = 'Ada has unfinished work.';
await click(give);
await next();
refuse = [409, { error: 'Ada has unfinished work.' }];
if (dialog()) await click(buttonOf(dialog(), 'Start'));
grid.cannot.compact = '';
await next();
check('a_refused_start_is_sent_and_said', changes().at(-1).url === '/api/storage/compact' && shown(body).includes('Ada has unfinished work.'), changes().at(-1));
sent.splice(sent.indexOf(changes().at(-1)), 1);
check('cancel_starts_nothing', !dialog() && changes().at(-1).url !== '/api/storage/compact');
await click(give);
await click(buttonOf(dialog(), 'Start'));
check('started', changes().at(-1).url === '/api/storage/compact' && text().includes('Copying the data file') && document.activeElement.className.includes('storage-job'), document.activeElement.className);
await click(buttonOf(page, 'Stop'));
check('stopping', buttonOf(page, 'Stop').disabled && text().includes('Stopping…') && page.contains(document.activeElement), text());
grid.job = null;
grid.results = [{ id: 7, kind: 'compact', automatic: false, mode: 'full', outcome: 'stopped', freed: 0 }];
const measuredBefore = changes().length;
await next();
check('result', text().includes('Nothing you stored was lost.') && spoken().startsWith('Stopped') && document.activeElement.className.includes('storage-results'), spoken());
check('a_compaction_needs_no_measuring', changes().length === measuredBefore);
grid.database.converted = true;
await next();
check('notice_goes', !text().includes('by itself yet'), text());

// --- cleaning up -------------------------------------------------------------------------------------------------
grid.cannot.cleanup = 'An upgrade is running.';
await next();
const clean = buttonOf(page, 'Clean up…');
check('reason_why_not', clean.disabled && text().includes('An upgrade is running.'));
grid.cannot.cleanup = '';
await next();
await click(clean);
let d = dialog();
let [details, pictures, attached, all, one, two, space] = [boxes(d)[0], boxes(d)[1], boxes(d)[2], ...boxes(d).slice(3)];
const ages = d.all().filter((n) => n.tagName === 'SELECT');
check('nothing_is_ticked', ![details, pictures, attached].some((n) => n.checked) && buttonOf(d, 'Preview').disabled);
check('ages', String(ages.map((n) => n.value)) === '90,90,365' && ages.every((n) => n.attrs['aria-label']), ages.map((n) => n.value));
check('space_by_itself', space.checked && space.disabled && shown(d).includes('Happens by itself afterwards'));
await tick(details);
check('can_look', !buttonOf(d, 'Preview').disabled);
await tick(all, false);
await tick(one, false);
await tick(two, false);
check('no_program_no_preview', buttonOf(d, 'Preview').disabled);
await tick(one, true);
await click(buttonOf(d, 'Preview'));
check('preview', JSON.stringify(changes().at(-1).data) === '{"days":{"details":90},"programs":[1]}', changes().at(-1));
check('question_is_read_out', d.all().some((n) => n.className === 'sr-only' && n.attrs.role === 'status' && n.textContent.startsWith('Remove these for good?')));
check('question', shown(d).includes('Remove these for good?') && shown(d).includes('The details of 2 tool steps older than 90 days') && shown(d).includes('This cannot be undone.') && document.activeElement === buttonOf(d, 'Cancel'), shown(d));
refuse = [409, { error: 'Something has changed.', code: 'plan_gone' }];
await click(buttonOf(d, 'Remove'));
check('counted_again', dialog() === d && shown(d).includes('The numbers were refreshed.') && changes().at(-1).url === '/api/storage/preview', shown(d));
refuse = [409, { error: 'An upgrade is running.' }];
await click(buttonOf(d, 'Remove'));
check('refusal_is_shown', dialog() === d && shown(d).includes('An upgrade is running.') && !buttonOf(d, 'Cancel').disabled, shown(d));
await click(buttonOf(d, 'Back'));
check('back', shown(d).includes('What to remove') && document.activeElement === details);
await click(buttonOf(d, 'Cancel'));
check('focus_after_cancel', !dialog() && document.activeElement === clean);
await click(clean);
d = dialog();
await tick(boxes(d)[0]);
await click(buttonOf(d, 'Preview'));
await click(buttonOf(d, 'Remove'));
check('cleaning', !dialog() && JSON.stringify(changes().at(-1).data) === '{"plan":"p1","compact":false}' && text().includes('Removing old pictures') && spoken().includes('25 %'), changes().at(-1));
grid.job = null;
grid.results = [{ id: 8, kind: 'cleanup', outcome: 'done', removed: { details: { count: 2, bytes: 1 }, pictures: { count: 0 }, attached: { count: 0 } }, freed: 7e6, skipped: ['Ada'], next: 'automatic', reason: '' }];
await next();
check('measures_after_it', changes().at(-1).url === '/api/storage/measure' && spoken().includes('Ada has unfinished work'), spoken());
grid.measuring = false;
await next();

// only the empty space, when that does not happen by itself
grid.settings.auto = false;
await next();
await click(clean);
d = dialog();
space = boxes(d).at(-1);
check('space_is_a_choice', !space.checked && !space.disabled);
await tick(space);
await click(buttonOf(d, 'Continue'));
await click(buttonOf(d, 'Start'));
check('only_space', changes().at(-1).url === '/api/storage/compact', changes().at(-1));
grid.job = null;
grid.settings.auto = true;
await next();

// --- the limit -----------------------------------------------------------------------------------------------------
const choice = page.all().find((n) => n.tagName === 'SELECT');
const before = changes().length;
choice.value = '50';
choice.fire('change');
await flush();
check('a_choice_alone_sends_nothing', changes().length === before);
await next();
check('the_choice_stays', choice.value === '50');
choice.value = '100';
await tick(limit);
d = dialog();
check('limit_asks', changes().at(-1).data.limit_mb === 100 && shown(d).includes('Keep at most 100 MB of tool details for each program?') && shown(d).includes('cannot be brought back') && document.activeElement === buttonOf(d, 'Cancel'), shown(d));
await click(buttonOf(d, 'Cancel'));
check('limit_cancelled', !limit.checked && changes().at(-1).url === '/api/storage/preview');
await tick(limit);
await click(buttonOf(dialog(), 'Switch on'));
check('limit_on', limit.checked && !dialog() && JSON.stringify(changes().at(-1).data) === '{"plan":"p1"}', changes().at(-1));
choice.value = '250';
choice.fire('change');
await flush();
check('raising_needs_no_question', !dialog() && JSON.stringify(changes().at(-1).data) === '{"limit_mb":250}', changes().at(-1));
choice.value = '50';
choice.fire('change');
await flush();
await click(buttonOf(dialog(), 'Cancel'));
check('lowering_asks_and_goes_back', choice.value === '250' && grid.settings.limit_mb === 250, choice.value);
await tick(limit, false);
check('limit_off', JSON.stringify(changes().at(-1).data) === '{"limit":false}' && !limit.checked);

// --- an answer without its end, and a poll that is older than an answer -------------------------------------
await tick(limit);
cut = true;
await click(buttonOf(dialog(), 'Switch on'));
check('no_end_is_said', Boolean(dialog()) && shown(dialog()).includes('It may have started all the same'), shown(body));
await click(buttonOf(dialog(), 'Cancel'));
Object.assign(grid.settings, { limit: false });
await next();
const old = JSON.stringify(grid);
let letGo;
slow = new Promise((resolve) => { letGo = () => resolve(old); });
const polling = next();
await tick(auto, false);
letGo();
await polling;
await flush();
check('an_old_poll_changes_nothing', !auto.checked && grid.settings.auto === false);
await next();

// --- no connection, and leaving -----------------------------------------------------------------------------------------
down = true;
await next();
check('the_page_stays', text().includes('Ada') && waits().length === 1);
down = false;
store.emit('storage', { programs: [1] });
await flush();
check('asks_after_an_event', sent.at(-1).url === '/api/storage' && waits().length === 1, waits());
view.destroy();
const count = sent.length;
store.emit('storage', { programs: [1] });
await flush();
check('nothing_after_leaving', sent.length === count && waits().length === 0);
down = true;
const page2 = new El('div');
const view2 = mountStorage(page2);
await flush();
const again = buttonOf(page2, 'Try again');
down = false;
await click(again);
check('load_again', Boolean(again) && shown(page2).includes('What takes up space'), shown(page2));
view2.destroy();
console.log(JSON.stringify(results));
"""


class TextsTests(_Harness):
    SOURCE = TEXTS


class ViewTests(_Harness):
    SOURCE = VIEW


class StaticTests(unittest.TestCase):
    def source(self, name: str) -> str:
        return strip_js_comments((WEB / "js" / name).read_text(encoding="utf-8"))

    def test_the_tab(self):
        ids = re.findall(r"\{ id: '(\w+)', label:", self.source("views/settings.js"))
        self.assertLess(ids.index("speech"), ids.index("storage"))
        self.assertLess(ids.index("storage"), ids.index("audit"))

    def test_no_markup_from_strings(self):
        for name in ("views/storage.js", "info.js", "storage-texts.js"):
            self.assertNotRegex(self.source(name), r"innerHTML|outerHTML|insertAdjacentHTML")

    def test_the_information_is_an_ordinary_button(self):
        source = self.source("info.js")
        self.assertNotRegex(source, r"keydown|keyup|mouseover|mouseenter|title:")
        self.assertIn("aria-expanded", source)

    def test_no_commands(self):
        for name in ("views/storage.js", "storage-texts.js"):
            self.assertNotRegex(self.source(name), r"sudo |commandLine|systemctl")


if __name__ == "__main__":
    unittest.main()
