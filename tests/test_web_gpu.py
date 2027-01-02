"""Settings > Use GPU (SPEC section 14): web/js/gpu-texts.js, web/js/views/gpu.js, the approval cards of GPU jobs and the
switch of a program.

The modules run under Node >= 22 (skipped otherwise) with the small fake DOM of test_web_updates.py, a fake server and
timers that the test fires itself. How it looks, the real focus and screen readers need a real browser.
"""

from __future__ import annotations

import re
import unittest

from test_web_static import strip_js_comments
from test_web_updates import VIEW, WEB, _Harness

DOM = VIEW[:VIEW.index("// --- a server ---")] + r"""
El.prototype.querySelectorAll = function (what) { return this.all().filter((n) => (what === '[data-key]' ? n.dataset.key : n.tagName === what.toUpperCase())); };
El.prototype.replaceWith = function () {};
Object.defineProperty(El.prototype, 'lastChild', { get() { return this.childNodes.at(-1) || null; } });
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${JSON.stringify(detail)}`; };
const visible = (node) => { let n = node; while (n) { if (n.hidden) return false; n = n.parentNode; } return true; };
const shown = (node) => (node.hidden ? '' : node.childNodes.map((n) => (n instanceof El ? shown(n) : n.textContent)).join(' '));
const buttonOf = (node, label) => node.all().find((n) => n.tagName === 'BUTTON' && visible(n) && shown(n).includes(label));
const click = async (node) => { if (!node.disabled) node.fire('click'); await flush(); };
const dialog = () => body.children.find((n) => n.tagName === 'DIALOG');
const switchOf = (node, title) => node.all().find((n) => n.attrs.role === 'switch' && node.all().find((t) => t.id === n.attrs['aria-labelledby'])?.textContent === title);

const offer = {
  format: 1, backend: 'mac-mlx', released: true, installed: false, converter_installed: false, situation: 'ready',
  verbs: ['on', 'off', 'test', 'model-add', 'model-remove', 'converter-add', 'remove-install', 'clear-halt'],
  install: [{ name: 'python', title: 'Python', version: '3.12', size_mb: 24 }, { name: 'mlx', title: 'MLX', version: '0.1', size_mb: 1000 }],
  converter: [{ name: 'gguf', title: 'Converter', version: '1', size_mb: 30 }],
  models: [{ name: 'small', title: 'Small <b>3B</b>', billions: 3, bits: 4, size_mb: 1800, license: 'Apache 2.0', installed: false }],
};
const off = {
  state: 'off', reason: '', help: '', platform: 'mac', locked: false, can_switch: true, preview: false,
  device: { name: 'Apple M2 Pro', memory_gb: 32, gpu_cores: 19 }, largest_billions: 24, offer, offer_digest: 'd1', free_gb: 200,
  memory_in_use_gb: 20, progress: null, checked: null, jobs: [], usage: {}, limits: { memory_gb: 19, train_hours: 6 },
  guide: { text: 't', sizing: [{ billions: 3, bits: 4, batch_size: 2, max_seq_length: 1024, num_layers: 16, rank: 8, memory_gb: 7.5, minutes_per_100_steps: 9 }] },
  sudo_programs: [], was_on: false, comes_back: false, tools: [], last_test: null, host_update: false, connected: false,
};
"""

TEXTS = DOM + r"""
const m = await mod('gpu-texts.js');
check('device', m.deviceText(off) === 'This Mac has an Apple M2 Pro with 32 GB of memory. It can fine-tune models up to about 24 billion parameters.', m.deviceText(off));
check('device_elsewhere', m.deviceText({ ...off, platform: 'windows', device: { name: 'NVIDIA X', memory_gb: 8 }, largest_billions: 0 }) === 'This computer has an NVIDIA X with 8 GB of memory. That is too little to train models.');
check('device_unknown', m.deviceText({ ...off, device: null }) === '');
const pc = (name, more = {}) => ({ ...off, platform: 'windows', state: 'unavailable', device: { name, memory_gb: 0, gpu_cores: 0 }, largest_billions: 0, offer: { ...offer, backend: 'none', situation: 'wrong-gpu', ...more } });
check('device_unavailable', m.deviceText({ ...off, state: 'unavailable' }) === 'This Mac has an Apple M2 Pro with 32 GB of memory.', m.deviceText({ ...off, state: 'unavailable' }));
check('device_without_memory', m.deviceText({ ...off, device: { name: 'Intel HD', memory_gb: 0 }, largest_billions: 0 }) === 'This Mac has an Intel HD.');
check('device_amd', m.deviceText(pc('AMD Radeon RX 7900 XTX', { backend: 'windows-rocm', situation: 'not-yet' })) === 'This computer has an AMD Radeon RX 7900 XTX. Preview: Cybertron sees this AMD card, but it cannot train on it yet.');
check('device_arc', m.deviceText(pc('Intel(R) Arc(TM) A770 Graphics')) === 'This computer has an Intel(R) Arc(TM) A770 Graphics. Experimental: Cybertron sees this Intel card, but it cannot train on it yet.');
check('device_other', m.deviceText(pc('Intel(R) UHD Graphics 770')).endsWith("Can't train on this GPU."));
check('size', m.size(620) === '620 MB' && m.size(3174) === '3.1 GB' && m.size(0) === '0 MB');
check('duration', m.duration(1) === '1 minute' && m.duration(40) === '40 minutes' && m.duration(150) === '2.5 hours' && m.duration(0) === '1 minute');

let q = m.onQuestion(off, 'password');
check('question_total', q.total === 'Together 1 GB. This Mac has 200 GB of free space.' && q.items.length === 2 && q.items[0].join() === 'Python 3.12,24 MB', q);
check('question_plain', !q.sudo && !q.login && !q.tight && !q.preview && q.confirm === 'Install and turn on', q);
q = m.onQuestion({ ...off, free_gb: 0, sudo_programs: ['Ada', 'Bob'], preview: true }, 'none');
check('question_conditions', q.sudo.startsWith('Ada, Bob have Sudo') && q.login.includes('no login') && q.tight && q.preview.startsWith('Preview'), q);
q = m.onQuestion({ ...off, offer: { ...offer, installed: true } }, 'password');
check('question_installed', q.items.length === 0 && q.installs === 'Nothing needs to be installed.' && q.confirm === 'Turn on' && q.total === '', q);

for (const state of ['off', 'setting_up', 'on', 'running', 'paused', 'halted', 'unavailable', 'zzz']) check(`state_${state}`, m.stateOf({ ...off, state }).title);
check('state_reason', m.stateOf({ ...off, state: 'paused', reason: 'You paused GPU jobs.' }).texts.join(' ') === 'You paused GPU jobs. Switch "Pause GPU jobs" off to go on.');
check('state_comes_back', m.stateOf({ ...off, comes_back: true }).texts.join().includes('comes back on by itself') && !m.stateOf({ ...off, was_on: true }).texts.join().includes('comes back') && m.stateOf({ ...off, host_update: true }).texts.join().includes('last upgrade'));

const win = (host_version, version, more = {}) => m.stateOf({ ...off, platform: 'windows', offer: { ...offer, host_version }, ...more }, version).texts.join(' ');
check('windows_needs_the_installer', win('1.9.2', '1.10.0').includes('run the Windows installer') && !win('1.10.0', '1.10.0').includes('installer') && !win('2.0.0', '1.10.0').includes('installer')
  && !win('', '1.10.0').includes('installer') && !win('1.9.2', '1.10.0', { platform: 'mac' }).includes('installer'), win('1.9.2', '1.10.0'));
const unheard = m.stateOf({ ...off, platform: 'windows', state: 'unavailable', offer: null, reason: 'Open the Cybertron app there once, then look here again.' }, '1.0.0').texts;
check('windows_not_heard', unheard[0] === 'Open the Cybertron app there once, then look here again.' && unheard[1].includes('Windows installer'), unheard);
const at = (phase, more = {}) => ({ ...off, state: 'setting_up', progress: { phase, done: 0, total: 0, failure: '', message: '', detail: '', request: 'on', ...more } });
['downloading', 'checking', 'installing', 'testing', 'starting'].forEach((phase, n) => {
  const rows = m.setupSteps(at(phase));
  check(`step_${phase}`, rows.length === 5 && rows.every((r, i) => r.state === (i < n ? 'done' : i === n ? 'now' : 'next')), rows);
});
check('step_waiting', m.setupSteps(at('waiting'))[0].label === 'Wait for this Mac' && m.setupSteps(at('waiting')).length === 6 && m.setupSteps({ ...off, state: 'setting_up' }).length === 0);
check('no_steps_for_a_model', m.setupSteps({ ...at('downloading'), state: 'on' }).length === 0 && m.phaseText({ ...at('downloading'), state: 'on' }) === 'Downloading');
for (const [request, title] of Object.entries({ 'model-add': 'Downloading a model', 'converter-add': 'Adding the converter', test: 'Testing', 'remove-install': 'Removing the training tools', '': 'This takes a moment' })) {
  const doc = at('downloading', { request });
  check(`one_thing_${request}`, m.setupSteps(doc).length === 0 && m.stateOf(doc).title === title && m.phaseText(doc) === 'Downloading', m.stateOf(doc));
}
check('setup_title', m.stateOf(at('downloading')).title === 'Setting up');
check('amount', m.amount(at('downloading', { done: 310, total: 620 }).progress).text === '310 MB of 620 MB' && m.amount(at('testing', { done: 4, total: 10 }).progress).text === '4 of 10 checks done');
check('no_amount', m.amount(null) === null && m.amount(at('installing').progress) === null && m.amount(at('failed', { done: 1, total: 2 }).progress) === null);
const failed = { ...at('failed', { message: 'The download did not work.', detail: 'x' }), state: 'off' };
check('outcome', m.outcome(failed).text === 'The download did not work.' && m.outcome(off) === null && m.outcome(at('downloading')) === null && m.outcome({ ...at('stopped'), state: 'off' }).text.includes('kept'));
const stopped = (more) => m.outcome({ ...at('stopped', more), state: 'off' });
check('an_ordinary_off_is_no_cancelled_setup', stopped({ request: 'off' }) === null && stopped({ request: '' }) === null);
check('a_cancelled_model', stopped({ request: 'model-add' }).title === 'Cancelled' && m.outcome({ ...failed, progress: { ...failed.progress, request: 'model-add' } }).title === 'That did not work');
check('ended_by_sudo', stopped({ request: '', failure: 'sudo', message: 'A program with sudo is running.' }).title === 'Use GPU was turned off' && stopped({ request: '', failure: 'halted', message: 'x' }) === null);
check('test_result', m.testResult(off, '').kind === 'info' && m.testResult({ ...off, checked: { passed: true } }, 'now').kind === 'ok' && m.testResult({ ...off, checked: { passed: false } }, 'now').text.includes('Run the test again'));
const last_test = { ok: false, at: '2027-01-02T10:00:00Z', message: 'It needed too much memory.' };
check('last_test', m.testResult({ ...off, last_test }, 'now').text.startsWith('It needed too much memory. No training') && m.testResult({ ...off, last_test: { ...last_test, ok: true } }, '').kind === 'ok'
  && m.testResult({ ...off, last_test, checked: { passed: true, at: '2027-01-03T10:00:00Z' } }, '').kind === 'ok' && m.testResult({ ...off, last_test, checked: { passed: true, at: '2027-01-01T10:00:00Z' } }, '').kind === 'error');

const job = { id: 'j1', program: 'p1', tool: 'gpu_lora_train', state: 'running', model: 'small', name: 'mails', step: 120, steps: 600, minutes_left: 25 };
check('job', m.jobTitle(job) === 'Train small, result mails' && m.jobLine(job) === 'Step 120 of 600, about 25 minutes left.', m.jobLine(job));
check('job_queued', m.jobLine({ ...job, state: 'queued', place: 2 }) === 'Number 2 in the queue.' && m.jobLine({ ...job, state: 'failed', error: 'No memory.' }) === 'No memory.');
const order = m.sortJobs([{ ...job, id: 'a', state: 'done', finished_at: '1' }, { ...job, id: 'b', state: 'done', finished_at: '2' }, { ...job, id: 'c', state: 'queued', place: 2 }, { ...job, id: 'd', state: 'queued', place: 1 }, job]);
check('job_order', order.map((j) => j.id).join('') === 'j1dcba', order.map((j) => j.id));
check('metrics', JSON.stringify(m.metricRows({ train_loss: 1.23456, some_thing: 2, deep: {} })) === '[["Training loss","1.235"],["Some thing","2"]]', m.metricRows({ train_loss: 1.23456 }));
check('hours', m.readHours('').hours === null && m.readHours('0').hours === null && m.readHours('2,5').hours === 2.5 && ['x', '-1', '200'].every((t) => m.readHours(t).problem));
check('ollama_name', m.ollamaNameProblem('my-model.1') === '' && ['', 'Big', '-x', 'a b', 'a'.repeat(65)].every((n) => m.ollamaNameProblem(n)));
check('guide', JSON.stringify(m.guideRows(off.guide)) === '[["3 billion","2","1024 tokens","about 7.5 GB","about 9 minutes"]]' && m.guideRows(null).length === 0, m.guideRows(off.guide));

const view = m.approvalView({ title: 'T', facts: [['Model', 'small'], 'bad'], warnings: ['W'], minutes: 40, memory_gb: 14, details: { digest: 'x' } }, { a: 1 });
check('approval', JSON.stringify(view) === JSON.stringify({ title: 'T', facts: [['Model', 'small'], ['Time', 'about 40 minutes'], ['Memory', 'about 14 GB']], warnings: ['W'], details: { digest: 'x', arguments: { a: 1 } } }), view);
check('approval_without_facts', m.approvalView(undefined, undefined, 'Ada').title === 'Ada wants to use the GPU of this computer.');
const tools = await mod('tools.js');
check('tool_names', tools.toolLabel('gpu_lora_train') === 'GPU · TRAIN' && tools.toolIcon('gpu_fuse') === 'chip' && tools.toolLabel('gpu_new_thing') === 'GPU · NEW THING');

const everything = JSON.stringify([m.onQuestion({ ...off, sudo_programs: ['A'], free_gb: 0 }, 'none'), m.clearHaltQuestion(off), m.converterQuestion(off), m.removeInstallQuestion(off),
  m.addModelQuestion(offer.models[0], off), m.removeModelQuestion(offer.models[0], off), ...['off', 'on', 'halted', 'paused'].map((state) => m.stateOf({ ...off, state }))]);
check('plain_words', !/bridge|\bgrid\b|\bVM\b|Lima|socket|terminal|command|password|gridctl|undefined|NaN|\[object/i.test(everything), everything);
console.log(JSON.stringify(results));
"""

PAGE = DOM + r"""
// --- a server ---------------------------------------------------------------------------------
const sent = [];
let doc = off;
let refuse = null;
let noUnits = false;
let down = false;
let gate = null; // a GET /api/gpu waits for it
const units = [{ id: 'u1', name: 'Coding', hours: 10, used_hours: 3, queued_hours: 6 }, { id: 'u2', name: 'Art', hours: null, used_hours: 0, queued_hours: 0 }];
const workspace = { models: [], results: [
  { id: 'mails', kind: 'adapter', model: 'small', program: 'p1', program_name: 'Ada', files: [{ name: 'a', bytes: 1048576 }] },
  { id: 'mails-full', kind: 'model', model: 'small', program: 'p1', program_name: 'Ada', files: [{ name: 'a', bytes: 1073741824 }] }] };
const after = { // what the server says after each POST
  '/api/gpu/on': () => ({ ...doc, state: 'setting_up', progress: { phase: 'downloading', done: 310, total: 1024, failure: '', message: '', detail: '', request: 'on' } }),
  '/api/gpu/off': () => ({ ...doc, state: 'off', progress: null }), '/api/gpu/pause': () => ({ ...doc, state: 'paused', reason: 'You paused GPU jobs.' }),
  '/api/gpu/resume': () => ({ ...doc, state: 'on', reason: '' }), '/api/gpu/stop': () => ({ ...doc, state: 'off', jobs: [], progress: { phase: 'stopped', done: 0, total: 0, failure: '', message: '', detail: '', request: 'off' } }),
  '/api/gpu/clear-halt': () => ({ ...doc, state: 'off' }),
};
globalThis.fetch = async (url, init = {}) => {
  const method = init.method || 'GET';
  sent.push({ url: String(url), method, data: init.body ? JSON.parse(init.body) : null, signal: init.signal });
  if (down) throw new TypeError('no connection');
  const answer = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
  if (method !== 'GET' && refuse) { const [status, error] = refuse; refuse = null; return answer({ error }, status); }
  if (method === 'POST') { doc = (after[url] || (() => doc))(); return answer(doc); }
  if (method === 'PUT') { units[0].hours = sent.at(-1).data.hours; return answer({ units }); }
  const now = doc;
  if (url === '/api/gpu') { await gate; return answer(now); }
  if (url === '/api/gpu/workspace') return answer(workspace);
  if (url === '/api/gpu/log') return answer({ entries: [{ at: '2027-01-01T10:00:00Z', text: '<i>Started</i>', who: 'page' }] });
  if (url === '/api/gpu/units') return noUnits ? answer({ error: 'no' }, 404) : answer({ units });
  return answer({ error: `no route ${method} ${url}` }, 404);
};
const changes = () => sent.filter((s) => s.method !== 'GET');
const last = () => `${changes().at(-1)?.url} ${JSON.stringify(changes().at(-1)?.data)}`;
const store = await mod('store.js');
const { mountGpu } = await mod('views/gpu.js');
store.applySnapshot({ version: '1', auth: 'none' });
const page = new El('div');
body.append(page);
const text = () => shown(page);
const spoken = () => page.all().find((n) => n.attrs.role === 'status').textContent;
const set = async (next) => { doc = next; await poll(); };
const active = () => document.activeElement;
const esc = async () => { dialog().fire('cancel'); await flush(); };

const view = mountGpu(page);
await flush();
const main = switchOf(page, 'Use GPU');
const pause = switchOf(page, 'Pause GPU jobs');
check('off', visible(main) && !main.checked && !visible(pause) && text().includes('Use GPU is off') && text().includes('Apple M2 Pro with 32 GB'), text());
check('off_no_stop', !buttonOf(page, 'Stop all jobs') && !buttonOf(page, 'Turn off') && !buttonOf(page, 'Cancel the setup') && !buttonOf(page, 'Test again'));
check('nothing_changed_by_itself', changes().length === 0 && polls()[0].ms === 10000);
check('guide_table', page.all().some((n) => n.tagName === 'TD' && n.textContent === 'about 7.5 GB'));
check('no_preview', !text().includes('Preview'));
check('no_model_before_the_setup', !buttonOf(page, 'Download') && text().includes('You can download models once Use GPU has been turned on.'));
check('server_text_is_text', text().includes('Small <b>3B</b>') && !page.all().some((n) => n.tagName === 'B'));

// --- switching on: one question ------------------------------------------------------------------
main.focus();
await click(main);
let d = dialog();
check('asks', d && shown(d).includes('Python 3.12: 24 MB') && shown(d).includes('Together 1 GB') && shown(d).includes('200 GB of free space') && shown(d).includes('no login'), shown(d));
check('asks_before_anything', changes().length === 0 && !main.checked && active() === buttonOf(d, 'Cancel'));
await esc();
check('esc_is_no', !dialog() && changes().length === 0 && active() === main && !main.checked);
doc = { ...off, sudo_programs: ['Ada'] };
await click(main);
check('sudo_first', shown(dialog()).includes('Ada has Sudo') && !buttonOf(dialog(), 'Install') && Boolean(buttonOf(dialog(), 'Close')), shown(dialog()));
await click(buttonOf(dialog(), 'Close'));
doc = { ...off, offer: null };
await click(main);
check('no_list_no_question', !dialog() && changes().length === 0 && shown(body).includes('has not arrived from this Mac yet'));
doc = off;
await click(main);
refuse = [409, 'What would be installed has changed.'];
await click(buttonOf(dialog(), 'Install and turn on'));
check('a_refusal_leaves_it_off', !main.checked && visible(main) && shown(body).includes('What would be installed has changed.'));
doc = { ...off, offer_digest: 'd2' };
await click(main);
await click(buttonOf(dialog(), 'Install and turn on'));
check('sends_the_list_that_was_shown', last() === '/api/gpu/on {"confirm":true,"offer_digest":"d2"}', last());

// --- the setup --------------------------------------------------------------------------------------
check('setting_up', text().includes('310 MB of 1 GB') && !visible(main) && Boolean(buttonOf(page, 'Cancel the setup')) && polls()[0].ms === 2000, text());
check('focus_on_the_heading', active().tagName === 'H2', active().tagName);
check('phase_is_said_without_numbers', spoken() === 'Downloading', spoken());
const cancel = buttonOf(page, 'Cancel the setup');
cancel.focus();
await set({ ...doc, progress: { ...doc.progress, done: 900 } });
check('a_poll_keeps_the_focus', active() === cancel && text().includes('900 MB of 1 GB') && spoken() === 'Downloading');
check('one_current_step', page.all().filter((n) => n.attrs['aria-current'] === 'step').length === 1);
await click(cancel);
check('cancelled', last() === '/api/gpu/off {}' && spoken() === 'The setup was cancelled. What was downloaded is kept.' && active() === main && text().includes('The setup was cancelled'), [last(), spoken()]);
await set({ ...doc, state: 'setting_up', progress: { phase: 'downloading', done: 1, total: 2, failure: '', message: '', detail: '', request: 'model-add' } });
check('a_model_while_off', text().includes('Downloading a model') && !text().includes('Turn on') && !text().includes('The setup') && Boolean(buttonOf(page, 'Cancel')), text());
await click(buttonOf(page, 'Cancel'));
check('a_model_is_cancelled', text().includes('Cancelled') && !text().includes('The setup was cancelled'), text());
await set({ ...doc, state: 'off', progress: { phase: 'failed', done: 0, total: 0, failure: 'sandbox', message: 'The safety check did not pass.', detail: '<u>line</u>', request: 'on' } });
check('failure', text().includes('Use GPU could not be turned on') && text().includes('The safety check did not pass.') && text().includes('<u>line</u>') && polls()[0].ms === 10000, text());
doc = off;
await poll();
await click(main);
await click(buttonOf(dialog(), 'Install and turn on'));
const installed = { ...offer, installed: true };
const ready = { ...off, state: 'on', tools: ['gpu_lora_train', 'gpu_ollama_add'], offer: installed, checked: { passed: true, at: '2027-01-01T10:00:00Z' } };
await set(ready);
check('on', main.checked && visible(main) && visible(pause) && !pause.checked && text().includes('Ready') && active() === main, active().tagName);

// --- pause, stop, off -----------------------------------------------------------------------------
await click(pause);
check('pause', last() === '/api/gpu/pause {}' && pause.checked && main.checked && text().includes('You paused GPU jobs.') && !dialog());
await click(pause);
check('resume', last() === '/api/gpu/resume {}' && !pause.checked);
check('off_says_what_ends', text().includes('ends running and waiting jobs. The last save of a running job is kept'), text());
check('stop_says_what_it_does', text().includes('Ends all jobs and turns Use GPU off. It stays off until you turn it on again.'));
await click(buttonOf(page, 'Stop all jobs now'));
check('stop_at_once', last() === '/api/gpu/stop {}' && !dialog() && text().includes('Use GPU is off') && visible(main) && !main.checked && !text().includes('cancelled'), text());
await set({ ...ready, state: 'halted' });
check('halted', text().includes('Stopped for safety') && !visible(main));
await click(buttonOf(page, 'Allow Use GPU again'));
check('allow_asks', dialog() && last() === '/api/gpu/stop {}');
await click(buttonOf(dialog(), 'Allow again'));
check('allow', last() === '/api/gpu/clear-halt {"confirm":true}' && visible(main) && !main.checked);
await set({ ...off, state: 'halted', offer: null });
check('allow_without_a_list', Boolean(buttonOf(page, 'Allow Use GPU again')));
await set(ready);
await click(main);
check('off_needs_no_question', last() === '/api/gpu/off {}' && !dialog() && !main.checked && active() === main);
await click(buttonOf(page, 'Remove the training tools'));
await click(buttonOf(dialog(), 'Remove'));
check('remove', last() === '/api/gpu/remove-install {"confirm":true}', last());

// --- jobs ------------------------------------------------------------------------------------------
const job = { id: 'j 1', program: 'p1', program_name: 'Ada', tool: 'gpu_lora_train', state: 'running', model: 'small', name: 'mails', step: 120, steps: 600, minutes_left: 25, metrics: { train_loss: 1.5 } };
await set({ ...ready, state: 'running', jobs: [job] });
check('job', text().includes('Train small, result mails') && text().includes('For Ada. Step 120 of 600, about 25 minutes left.') && text().includes('Training loss'), text());
const stopJob = page.all().find((n) => n.attrs['aria-label'] === 'Cancel: Train small, result mails');
const numbers = page.all().find((n) => n.tagName === 'DETAILS' && shown(n).startsWith('Numbers'));
numbers.open = true;
stopJob.focus();
await set({ ...doc, jobs: [{ ...job, step: 130, metrics: { train_loss: 1.25 } }] });
check('job_is_patched', page.contains(stopJob) && active() === stopJob && page.contains(numbers) && numbers.open && text().includes('Step 130') && text().includes('1.25'));
await click(stopJob);
check('job_cancel_asks', shown(dialog()).includes('cannot go on later'));
await click(buttonOf(dialog(), 'Cancel the job'));
check('job_cancel', last() === '/api/gpu/jobs/p1/j%201/cancel {}', last());
await set({ ...ready, jobs: [{ ...job, state: 'done', finished_at: '2027-01-01T11:00:00Z' }] });
check('job_done', !visible(stopJob) && text().includes('Done') && active().tagName === 'H2', active().tagName);

// --- results and Ollama -------------------------------------------------------------------------------
await set({ ...doc, tools: ['gpu_lora_train'] });
check('ollama_only_when_it_works', !buttonOf(page, 'Add to Ollama'));
await set({ ...doc, tools: ready.tools });
check('only_finished_models', page.all().filter((n) => n.tagName === 'BUTTON' && shown(n).includes('Add to Ollama')).length === 1 && text().includes('from small'));
await click(buttonOf(page, 'Add to Ollama'));
const name = dialog().all().find((n) => n.tagName === 'INPUT');
check('ollama_says_the_name', name.value === 'mails-full');
name.value = 'Big Name';
await click(buttonOf(dialog(), 'Add to Ollama'));
check('ollama_bad_name', dialog() && shown(dialog()).includes('Use small letters') && active() === name);
name.value = 'my-model';
refuse = [409, 'That name is taken.'];
await click(buttonOf(dialog(), 'Add to Ollama'));
check('ollama_refused', dialog() && shown(dialog()).includes('That name is taken.'));
await click(buttonOf(dialog(), 'Add to Ollama'));
check('ollama', !dialog() && last() === '/api/gpu/ollama {"program":"p1","model":"mails-full","name":"my-model","confirm":true}', last());

// --- models, converter, test ---------------------------------------------------------------------------
const download = page.all().find((n) => n.attrs['aria-label'] === 'Download Small <b>3B</b>');
await click(download);
check('model_asks', shown(dialog()).includes('1.8 GB') && shown(dialog()).includes('License: Apache 2.0'), shown(dialog()));
await click(buttonOf(dialog(), 'Cancel'));
check('model_no', changes().at(-1).url === '/api/gpu/ollama');
await click(download);
await click(buttonOf(dialog(), 'Download'));
check('model_add', last() === '/api/gpu/models {"name":"small","add":true,"confirm":true}', last());
const withModel = { ...installed, models: [{ ...offer.models[0], installed: true }] };
await set({ ...ready, offer: withModel });
const remove = page.all().find((n) => n.attrs['aria-label'] === 'Remove Small <b>3B</b>');
await click(remove);
await click(buttonOf(dialog(), 'Remove'));
check('model_remove', last() === '/api/gpu/models {"name":"small","add":false,"confirm":true}', last());
await click(buttonOf(page, 'Add the converter'));
check('converter_asks', shown(dialog()).includes('Converter 1 (30 MB)'));
await click(buttonOf(dialog(), 'Install'));
check('converter', last() === '/api/gpu/converter {"confirm":true,"offer_digest":"d1"}', last());
await click(buttonOf(page, 'Test again'));
check('test_again', last() === '/api/gpu/test {}' && text().includes('This Mac can train models'));
await set({ ...ready, offer: { ...withModel, verbs: ['on', 'off'] } });
check('only_what_the_host_knows', !buttonOf(page, 'Test again') && !buttonOf(page, 'Add the converter') && !page.all().some((n) => visible(n) && /^(Remove|Download) Small/.test(n.attrs['aria-label'] || '')));

// --- units ----------------------------------------------------------------------------------------------
await set(ready);
check('units', text().includes('3 hours used in the last 7 days, 6 more waiting or running') && text().includes('Art'), text());
const hours = page.all().find((n) => n.className === 'gpu-hours');
check('unit_hours', hours.value === '10');
hours.focus();
hours.value = '12';
store.emit('gpu');
for (const [id, t] of [...timers]) if (t.ms === 300) { timers.delete(id); t.fn(); }
await flush();
await set({ ...ready, jobs: [{ ...job, state: 'queued' }] });
check('typing_stays', hours.value === '12' && active() === hours);
const form = page.all().find((n) => n.tagName === 'FORM');
hours.value = 'many';
form.fire('submit'); await flush();
check('hours_checked', text().includes('Enter a number of hours') && !last().includes('units'));
hours.value = '12';
form.fire('submit'); await flush();
check('hours_saved', last() === '/api/gpu/units/u1 {"hours":12}' && hours.value === '12', last());

let slow;
const real = globalThis.fetch;
const held = new Promise((r) => { slow = r; });
globalThis.fetch = async (url, init = {}) => { const a = await real(url, init); if (url === '/api/gpu/units' && !init.method) await held; return a; };
await poll(); // this answer still has the old hours
globalThis.fetch = real;
hours.value = '20';
form.fire('submit'); await flush();
slow(); await flush();
check('an_old_answer_does_not_bring_old_hours_back', hours.value === '20', hours.value);
units.pop();
await poll();
check('a_deleted_unit_goes', !text().includes('Art'), text());

// --- the log -------------------------------------------------------------------------------------------
check('log_only_when_open', !sent.some((s) => s.url === '/api/gpu/log'));
const log = page.all().find((n) => n.tagName === 'DETAILS' && shown(n).startsWith('What happened'));
log.open = true;
log.fire('toggle'); await flush();
check('log', shown(log).includes('<i>Started</i> (page)') && !log.all().some((n) => n.tagName === 'I'), shown(log));

// --- an old answer never covers a newer one ------------------------------------------------------------------
await set(ready);
let open;
gate = new Promise((r) => { open = r; });
await poll(); // asked while it is still on
await click(main);
gate = null; open(); await flush();
check('old_answer_is_dropped', !main.checked && text().includes('Use GPU is off'), text());
if (!polls().length) results.old_answer_is_dropped = 'FAILED no poll';

// --- locked, unavailable, preview -----------------------------------------------------------------------------
await set({ ...off, locked: true, can_switch: false, reason: 'Use GPU is locked on this computer.' });
check('locked_no_switch', !visible(main) && text().includes('Use GPU is locked on this computer.') && !buttonOf(page, 'Turn off'));
await set({ ...ready, locked: true, can_switch: false });
check('locked_but_on', !visible(main) && visible(pause) && Boolean(buttonOf(page, 'Turn off')) && Boolean(buttonOf(page, 'Stop all jobs')) && !buttonOf(page, 'Test again'));
await click(buttonOf(page, 'Turn off'));
check('locked_turn_off', last() === '/api/gpu/off {}');
await set({ ...off, platform: 'linux', state: 'unavailable', can_switch: false, device: null, offer: null, guide: {}, reason: 'This computer has no GPU that can train.', help: 'why' });
check('unavailable', !visible(main) && !visible(pause) && !text().includes('GPU hours per unit') && text().includes('Not available on this device') && text().includes('no GPU that can train') && text().includes('Technical details')
  && page.all().filter((n) => n.tagName === 'BUTTON' && visible(n) && n.className !== 'small').length === 0, text());
await set({ ...off, state: 'unavailable', connected: true, can_switch: false, was_on: true, reason: 'The GPU part of this Mac does not answer at the moment.' });
check('silent_says_so', text().includes('Use GPU does not answer') && !text().includes('Not available on this device') && !visible(main), text());
check('silent_can_be_turned_off', Boolean(buttonOf(page, 'Turn off')));
await click(buttonOf(page, 'Turn off'));
check('silent_turned_off', last() === '/api/gpu/off {}' && changes().at(-1).method === 'POST');
await set({ ...off, state: 'halted', connected: true, can_switch: false });
check('halted_can_be_turned_off', Boolean(buttonOf(page, 'Turn off')) && Boolean(buttonOf(page, 'Allow Use GPU again')));
await set({ ...off, state: 'setting_up', connected: true, can_switch: false });
const ways = () => page.all().filter((n) => n.tagName === 'BUTTON' && visible(n) && /^\s*(Turn off|Cancel)/.test(shown(n))).map((n) => shown(n).trim());
check('connecting_has_one_way_out', ways().join() === 'Turn off', ways());
await set({ ...off, state: 'setting_up', can_switch: false, progress: { phase: 'testing', done: 0, total: 0, failure: '', message: '', detail: '', request: 'on' } });
check('setup_has_one_way_out', ways().join() === 'Cancel the setup', ways());
await set({ ...ready, connected: true });
check('the_switch_is_enough', visible(main) && main.checked && !buttonOf(page, 'Turn off'));
await set({ ...off, platform: 'windows', preview: true });
check('preview', text().includes('Preview') && text().includes('not been tried on real hardware'));
await set({ ...off, offer: installed, last_test: { ok: false, at: '2027-01-01T10:00:00Z', message: 'It needed too much memory.' } });
check('last_test_while_off', text().includes('The test did not pass') && text().includes('It needed too much memory.'), text());

check('switches_are_built_once', page.all().filter((n) => n.attrs.role === 'switch').length === 2 && page.contains(main) && page.contains(pause));
const ids = page.all().map((n) => n.id).filter(Boolean);
check('ids_are_unique', new Set(ids).size === ids.length);
check('every_request_has_a_limit', sent.every((s) => s.signal instanceof AbortSignal));
view.destroy();
check('no_poll_after_leaving', polls().length === 0);

// --- without units; and a server that does not answer --------------------------------------------------------
noUnits = true;
doc = ready;
const page2 = new El('div');
body.append(page2);
const view2 = mountGpu(page2);
await flush();
check('no_units_no_area', !shown(page2).includes('GPU hours per unit'), shown(page2));
view2.destroy();
down = true;
const page3 = new El('div');
body.append(page3);
const view3 = mountGpu(page3);
await flush();
check('load_error', Boolean(buttonOf(page3, 'Try again')));
down = false;
await click(buttonOf(page3, 'Try again'));
check('load_again', shown(page3).includes('Ready'), shown(page3));
view3.destroy();

// --- the same hours in the unit's own settings (Teams) ------------------------------------------------
globalThis.fetch = real;
[noUnits, down, refuse, gate] = [false, false, null, null];
const { gpuHoursDialog } = await mod('views/teams-org-dialogs.js');
const ctx = { unit: () => ({ name: 'Coding' }) };
doc = ready;
units[0].hours = 10;
await gpuHoursDialog(ctx, 'u1');
const field = dialog().all().find((n) => n.tagName === 'INPUT');
check('unit_dialog', field.value === '10' && shown(dialog()).includes('3 hours used in the last 7 days') && active() === field, shown(dialog()));
field.value = 'many';
dialog().all().find((n) => n.tagName === 'FORM').fire('submit'); await flush();
check('unit_dialog_checks', shown(dialog()).includes('Enter a number of hours'));
field.value = '';
dialog().all().find((n) => n.tagName === 'FORM').fire('submit'); await flush();
check('unit_dialog_saves', last() === '/api/gpu/units/u1 {"hours":null}', last());
doc = { ...off, state: 'unavailable', reason: 'Not available on this device.', connected: false };
await gpuHoursDialog(ctx, 'u1');
check('unit_dialog_without_a_gpu', shown(dialog()).includes('Not available on this device.') && !dialog().all().some((n) => n.tagName === 'INPUT'));
console.log(JSON.stringify(results));
"""

CARDS = DOM + r"""
const sent = [];
let doc = off;
let program = { id: 1, name: 'Ada', allow_internet: false, allow_sudo: false, local_network: [], host_gpu_tools: false };
globalThis.fetch = async (url, init = {}) => {
  const method = init.method || 'GET';
  const data = init.body ? JSON.parse(init.body) : null;
  sent.push({ url: String(url), method, data });
  const answer = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
  if (url === '/api/gpu') return answer(doc);
  if (url === '/api/features') return answer({ locks: {} });
  if (method === 'PUT' && url === '/api/programs/1') { program = { ...program, ...data }; return answer({ program }); }
  if (method === 'POST') return answer({ ok: true });
  return answer({ resources: [], shared: [] });
};
const store = await mod('store.js');
const { approvalActions, gpuApproval, initApprovalsIndicator } = await mod('approvals.js');

// --- cards ------------------------------------------------------------------------------------------
const gpu = { title: 'Ada wants to train <b>small</b>.', facts: [['Dataset', 'mails']], warnings: ['It can take long.'], minutes: 40, memory_gb: 14, details: { digest: 'abc' } };
const card = gpuApproval(gpu, { model: 'small' }, 'Ada');
check('card', ['Ada wants to train <b>small</b>.', 'mails', 'about 40 minutes', 'about 14 GB', 'It can take long.'].every((t) => shown(card).includes(t)) && !card.all().some((n) => n.tagName === 'B'), shown(card));
const details = card.all().find((n) => n.tagName === 'DETAILS');
check('card_details', !details.open && shown(details).includes('abc') && shown(details).includes('"model": "small"'));
check('card_details_stay_open', gpuApproval(gpu, {}, 'Ada', true).all().find((n) => n.tagName === 'DETAILS').open);
const actions = approvalActions(7, 'gpu_lora_train');
check('never_always_allow', Boolean(buttonOf(actions, 'Approve')) && Boolean(buttonOf(actions, 'Deny')) && !buttonOf(actions, 'Always allow'));
check('others_keep_it', Boolean(buttonOf(approvalActions(8, 'shell_exec'), 'Always allow')));
await click(buttonOf(actions, 'Approve'));
check('approve', sent.at(-1).url === '/api/approvals/7' && JSON.stringify(sent.at(-1).data) === '{"decision":"approve","always":false}', sent.at(-1));

store.applySnapshot({ version: '1', programs: [program], pending_approvals: [
  { id: 1, program_id: 1, tool: 'gpu_lora_train', args: { model: 'small' }, gpu, created_at: '2027-01-01T10:00:00Z' },
  { id: 2, program_id: 1, tool: 'shell_exec', args: { command: 'ls' }, created_at: '2027-01-01T10:00:00Z' },
  { id: 3, program_id: 1, tool: 'gpu_job_cancel', args: { job: 'j1' }, gpu: null, rule: { text: 'Ask me first' }, created_at: '2027-01-01T10:00:00Z' }] });
const indicator = new El('button');
indicator.getBoundingClientRect = () => ({ bottom: 0, right: 0 });
const create = document.createElement;
document.createElement = (tag) => { const node = create(tag); node.style = {}; return node; };
globalThis.innerWidth = 800;
body.append(indicator);
initApprovalsIndicator(indicator, { openProgram() {} });
await click(indicator);
const pop = body.all().find((n) => n.className.includes('approvals-pop'));
const items = pop.all().filter((n) => n.className === 'approval-item');
check('popover', shown(items[0]).includes('Ada wants to train') && !shown(items[0]).includes('Always allow') && shown(items[1]).includes('ls') && shown(items[1]).includes('Always allow'), shown(pop));
check('popover_names_the_tool_when_only_a_rule_asks', /cancel/i.test(shown(items[2])) && shown(items[2]).includes('Ask me first') && !shown(items[2]).includes('Always allow'), shown(items[2]));

// --- the switch of a program --------------------------------------------------------------------------
const { mountResources } = await mod('views/resources.js');
const page = new El('div');
body.append(page);
const view = mountResources(page, 1);
await flush();
const toggle = switchOf(page, 'Use GPU');
const event = async () => { store.applyEvent('gpu.updated', {}); for (const [id, t] of [...timers]) if (t.ms === 300) { timers.delete(id); t.fn(); } await flush(); };
check('program_switch', visible(toggle) && !toggle.checked && shown(page).includes('Use GPU is off in Settings'), shown(page));
check('program_switch_has_info', page.all().some((n) => n.attrs['aria-label'] === 'About: Use GPU'));
await click(toggle);
check('program_switch_on', JSON.stringify(sent.at(-1).data) === '{"host_gpu_tools":true}' && toggle.checked, sent.at(-1));
doc = { ...off, state: 'on' };
await event();
check('program_switch_no_note', visible(toggle) && !shown(page).includes('Use GPU is off in Settings'));
doc = { ...off, state: 'unavailable', reason: 'No GPU here.' };
await event();
check('program_switch_unavailable', !visible(toggle) && shown(page).includes('No GPU here.'));
doc = { ...off, state: 'unavailable', connected: true, reason: 'No answer.' };
await event();
check('program_switch_without_an_answer', visible(toggle) && shown(page).includes('Use GPU: No answer.'), shown(page));
doc = { ...off, locked: true, reason: 'It is locked.' };
await event();
check('program_switch_locked', !visible(toggle) && shown(page).includes('It is locked.'));
doc = { ...off, state: 'on', locked: true };
await event();
check('program_switch_locked_but_on', visible(toggle));
view.destroy();
console.log(JSON.stringify(results));
"""


class GpuTextTests(_Harness):
    SOURCE = TEXTS

    def test_all(self):
        self.check_all(40)


class GpuPageTests(_Harness):
    SOURCE = PAGE

    def test_all(self):
        self.check_all(64)


class GpuCardTests(_Harness):
    SOURCE = CARDS

    def test_all(self):
        self.check_all(15)


class GpuStaticTests(unittest.TestCase):
    def source(self, name):
        return strip_js_comments((WEB / "js" / name).read_text(encoding="utf-8"))

    def test_the_tab_is_after_storage_and_before_the_audit_log(self):
        ids = re.findall(r"\{ id: '([\w-]+)', label:", self.source("views/settings.js"))
        self.assertEqual(ids[ids.index("storage"):][:2], ["storage", "gpu"])
        self.assertIn("audit", ids[ids.index("gpu"):])
        self.assertIn("{ id: 'gpu', label: 'Use GPU'", self.source("views/settings.js"))

    def test_it_is_turned_on_only_through_the_question(self):
        view = self.source("views/gpu.js")
        self.assertEqual(view.count("'/api/gpu/on'"), 1)
        self.assertIn("return askToTurnOn(doc);", view)

    def test_words(self):
        """What people read never names the parts inside, and never asks for a command."""
        for name in ("gpu-texts.js", "views/gpu.js"):
            text = self.source(name)
            for word in (r"\bbridge\b", r"\bgrid\b", r"\bVM\b", r"\bLima\b", r"\bsocket", r"\bterminal\b", r"gridctl",
                         r"https?://", r"commandLine", r"/Users"):
                self.assertNotRegex(text, word, name)

    def test_the_tab_has_one_name(self):
        for name in ("switch-texts.js", "gpu-texts.js", "views/gpu.js", "views/resources.js"):
            self.assertNotRegex(self.source(name), r"under GPU|Settings > GPU", name)
        info = self.source("switch-texts.js")
        self.assertIn("Running and waiting jobs end; the last save is kept as a result.", info)

    def test_the_cards_are_told_in_the_words_of_the_helper(self):
        helper = (WEB.parent / "windows" / "Cybertron-Gpu.ps1").read_text(encoding="utf-8")
        for key in ("amd-preview", "intel-experimental", "cannot"):
            text = re.search(r"^    '%s' += ['\"](.*)['\"]$" % key, helper, re.M).group(1)
            self.assertIn(text, self.source("gpu-texts.js"), key)

    def test_chat_uses_the_same_card(self):
        chat = self.source("views/chat.js")
        self.assertIn("gpuApproval(tool.gpu, tool.args, program?.name, wasOpen('.approval-detail'))", chat)


del _Harness        # or its empty base class is collected here too

if __name__ == "__main__":
    unittest.main()
