// Settings > Use GPU (SPEC section 14): the switch "Use GPU", its setup, and what runs on the GPU. What is said about it
// comes from ../gpu-texts.js.
//
// The page shows what GET /api/gpu says, and each POST answers the same document. Switches, the buttons of the status
// card and the rows of the jobs are built once and then patched, so a poll never takes the keyboard focus away.

import { api, errorText, listOf } from '../api.js';
import { h, button, icon, replace, busy, fullTime, clockTime } from '../dom.js';
import { on, state } from '../store.js';
import { confirmDialog, openModal, toast, toastError } from '../modal.js';
import { featureToggle } from '../feature-toggle.js';
import { SWITCH_INFO } from '../switch-texts.js';
import { field, nextId } from '../forms.js';
import {
  addModelQuestion, amount, cancelled, clearHaltQuestion, converterQuestion, deviceText, facts, forOllama, GUIDE_HEAD, GUIDE_TEXT, guideRows,
  isBusy, isOn, jobEnded, jobLine, jobState, jobTitle, lastTest, metricRows, modelLine, ollamaNameProblem, onQuestion, outcome, phaseText, place,
  PREVIEW, readHours, removeInstallQuestion, removeModelQuestion, requestOf, resultKind, resultSize, setupSteps, sortJobs, stateOf, testResult, unitLine,
} from '../gpu-texts.js';

const ACTIVE_MS = 2000;
const IDLE_MS = 10000;
const EVENT_MS = 300; // events can come in bursts
const ANSWER_MS = 20000;
const ACT_MS = 60000;
const within = (ms) => ({ signal: AbortSignal.timeout(ms) });

const ICONS = { ok: 'check', info: 'clock', warn: 'warn', error: 'warn' };

const paragraph = (text, cls = '') => (text ? h('p', { class: cls, text }) : null);
const fold = (title, text) => (text ? h('details', { class: 'advanced' }, h('summary', { text: title }), h('p', { class: 'gpu-detail', text })) : null);

function notice({ kind, title, text, texts = [text], detail = '' }) {
  return h('div', { class: ['test-result', kind === 'info' ? '' : `is-${kind}`] }, icon(ICONS[kind]),
    h('div', null, h('p', { class: 'test-title', text: title }), texts.map((line) => paragraph(line)), fold('Technical details', detail)));
}

const factList = (rows) => h('dl', { class: 'facts' }, rows.map(([label, value]) => h('div', null, h('dt', { text: label }), h('dd', { text: value }))));

/** The one question before Use GPU goes on. Promise<boolean> */
function askToTurnOn(doc) {
  return new Promise((resolve) => {
    const q = onQuestion(doc, state.auth);
    let answer = false;
    const text = h('p', { class: 'modal-text', id: nextId('gpu-on'), text: q.text });
    const blocked = q.sudo || q.tight; // then there is nothing to say yes to
    const ok = blocked ? null : button(q.confirm, { icon: 'chip', cls: 'primary' });
    const cancel = button(blocked ? 'Close' : 'Cancel', { cls: 'ghost' });
    const warn = (line) => (line ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('div', null, h('p', { text: line }))) : null);
    const modal = openModal({
      title: q.title,
      cls: 'modal-sm gpu-modal',
      describedBy: text.id,
      body: h('div', { class: 'stack' }, warn(q.sudo), warn(q.tight), text, paragraph(q.device),
        h('div', { class: 'gpu-installs' }, h('p', { text: q.installs }),
          q.items.length ? h('ul', { class: 'update-points' }, q.items.map(([name, size]) => h('li', { text: `${name}: ${size}` }))) : null,
          paragraph(q.total)),
        paragraph(q.after), paragraph(q.privacy), paragraph(q.login), paragraph(q.preview)),
      actions: [cancel, ok],
      onClose: () => resolve(answer),
    });
    cancel.addEventListener('click', () => modal.close());
    if (ok) {
      ok.addEventListener('click', () => {
        answer = true;
        modal.close();
      });
    }
    cancel.focus();
  });
}

/** Which name a finished model gets in Ollama. send(name) does it. Promise<boolean>: it was sent. */
function askForOllama(result, doc, send) {
  return new Promise((resolve) => {
    let sent = false;
    let sending = false;
    const input = h('input', { type: 'text', value: result.id, maxLength: 64, autocomplete: 'off', spellcheck: false, class: 'mono' });
    const text = h('p', { class: 'modal-text', id: nextId('ollama'), text: `${result.id} is copied into Ollama on ${place(doc)}. After that you can choose it like any other model.` });
    const error = h('p', { class: 'field-error', role: 'alert' });
    const ok = button('Add to Ollama', { cls: 'primary', type: 'submit' });
    const cancel = button('Cancel', { cls: 'ghost' });
    const form = h('form', { class: 'stack', novalidate: true }, text,
      field('Name in Ollama', input, { hint: 'This is the name you look for later. Small letters, digits, dots and dashes.' }), error);
    const modal = openModal({
      title: 'Add to Ollama?', cls: 'modal-sm', describedBy: text.id, guard: () => !sending, body: form, actions: [cancel, ok],
      onClose: () => resolve(sent),
    });
    async function submit(e) {
      e.preventDefault();
      if (sending) return;
      const name = input.value.trim();
      error.textContent = ollamaNameProblem(name);
      if (error.textContent) {
        input.focus();
        return;
      }
      sending = true;
      cancel.disabled = true;
      try {
        await busy(ok, () => send(name));
        sent = true;
      } catch (err) {
        error.textContent = errorText(err);
      }
      sending = false;
      cancel.disabled = false;
      if (sent) modal.close();
      else input.focus();
    }
    form.addEventListener('submit', submit);
    ok.addEventListener('click', submit);
    cancel.addEventListener('click', () => modal.close());
    input.focus();
  });
}

export function mountGpu(container) {
  let dead = false;
  let timer = 0;
  let eventTimer = 0;
  let doc = null; // GET /api/gpu
  let turn = 0; // counts the changes this page makes, so that an older answer never covers a newer one
  let agreed = ''; // digest of the list that was shown with the question
  let said = null; // what was just cancelled here, until something else happens
  let workspace = null; // {models, results}
  let units = null;
  let unitTurn = 0; // as turn, for the hours
  let extrasFor = null; // what the workspace and the units were loaded for
  const drawn = new WeakMap(); // element → what it shows: a part is only built again when that changes
  const jobRows = new Map(); // program/job → its row
  const unitRows = new Map(); // id → its row

  // --- built once ---

  const spoken = h('p', { class: 'sr-only', role: 'status' });
  const preview = h('span', { class: 'badge badge-changed', hidden: true, text: 'Preview' });
  const heading = h('h2', { tabIndex: -1 }, 'Use GPU ', preview);
  const status = h('div', { class: 'stack' });
  const steps = h('div', { class: 'stack' });
  const bar = h('progress', { class: 'gpu-bar' });
  const barText = h('span', { class: 'hint' });
  const barRow = h('div', { class: 'gpu-progress', hidden: true }, bar, barText);
  const result = h('div', { tabIndex: -1 });
  const ended = h('div', { class: 'stack' });

  const mainSwitch = featureToggle({
    title: 'Use GPU',
    hint: 'Programs you allow can ask to train models on this computer.',
    info: SWITCH_INFO.useGpu,
    ask: async () => {
      await refresh(); // the newest list, and who has sudo now
      if (dead) return false;
      if (!doc.offer) {
        toast(`The list of what would be installed has not arrived from ${place(doc)} yet. Try again in a moment.`);
        return false;
      }
      agreed = doc.offer_digest;
      return askToTurnOn(doc);
    },
    apply: async (next) => {
      await send(next ? '/api/gpu/on' : '/api/gpu/off', next ? { confirm: true, offer_digest: agreed } : {});
      return Boolean(doc && isOn(doc));
    },
    focusAfter: () => (doc && doc.state === 'setting_up' ? heading : null),
  });
  const pauseSwitch = featureToggle({
    title: 'Pause GPU jobs',
    info: SWITCH_INFO.pauseGpu,
    apply: async (next) => {
      await send(next ? '/api/gpu/pause' : '/api/gpu/resume');
      return doc.state === 'paused';
    },
  });
  // Under a lock or without an answer there is no switch, but what is on can always be turned off.
  const offBtn = button('Turn off', { icon: 'power', onClick: () => act(offBtn, '/api/gpu/off') });
  const cancelBtn = button('Cancel the setup', { icon: 'close', cls: 'warn', onClick: () => cancelSetup() });
  const cancelLabel = cancelBtn.lastChild;
  const offHint = h('p', { class: 'hint', text: 'Turning it off ends running and waiting jobs. The last save of a running job is kept as a result.' });
  const stopBtn = button('Stop all jobs now', { icon: 'stop', cls: 'danger', onClick: () => act(stopBtn, '/api/gpu/stop') });
  const allowBtn = button('Allow Use GPU again', { icon: 'check', cls: 'primary', onClick: () => act(allowBtn, '/api/gpu/clear-halt', clearHaltQuestion) });
  const stopHint = h('span', { class: 'hint', text: 'Ends all jobs and turns Use GPU off. It stays off until you turn it on again.' });
  const stopRow = h('div', { class: 'update-check' }, stopBtn, stopHint);
  const setupHint = h('p', { class: 'hint' });
  const mainCard = h('div', { class: 'card stack' }, heading,
    h('p', { text: 'Your programs can teach AI models something new on the graphics chip (GPU) of this computer. Nothing is trained without your yes.' }),
    status, steps, barRow, result, setupHint, cancelBtn, mainSwitch.node, pauseSwitch.node, stopRow, offBtn, offHint, allowBtn, ended);

  const testBtn = button('Test again', { icon: 'restart', onClick: () => act(testBtn, '/api/gpu/test') });
  const testText = h('div');
  const testCard = card('Safety test', testText, h('div', { class: 'form-actions' }, testBtn));

  const jobList = h('ul', { class: 'gpu-list' });
  const noJobs = h('p', { class: 'hint', text: 'No jobs yet. Switch on "Use GPU" in the Resources of a program, and ask it to train a model.' });
  const jobCard = card('Jobs', noJobs, jobList);

  const resultList = h('div');
  const resultCard = card('Results', resultList);
  const modelList = h('div');
  const modelCard = card('Models to train', h('p', { class: 'hint', text: 'Programs can only train models that you downloaded here. You are asked about each one.' }), modelList);
  const converterBtn = button('Add the converter', { icon: 'download', onClick: () => act(converterBtn, '/api/gpu/converter', converterQuestion, () => ({ confirm: true, offer_digest: doc.offer_digest })) });
  const converterText = h('p', { class: 'hint', text: 'Turns a trained model into one file that Ollama and other programs can run. You need it only for that.' });
  const converterCard = card('Converter for Ollama (optional)', converterText, h('div', { class: 'form-actions' }, converterBtn));
  const guideBox = h('div', { class: 'stack' });
  const guideCard = card('What fits on this computer', guideBox);
  const unitList = h('ul', { class: 'gpu-list' });
  const unitCard = card('GPU hours per unit', h('p', { class: 'hint', text: 'How many hours in 7 days the manager of a unit can ask for. Empty: none. You still approve each job.' }), unitList);
  const logList = h('div');
  const logFold = h('details', { class: 'advanced' }, h('summary', { text: 'What happened' }), logList);
  const logCard = card('Log', logFold);
  logFold.addEventListener('toggle', () => loadLog());
  const removeBtn = button('Remove the training tools', { icon: 'trash', cls: 'danger', onClick: () => act(removeBtn, '/api/gpu/remove-install', removeInstallQuestion) });
  const removeCard = card('Installed tools', h('p', { class: 'hint', text: 'Deletes what the setup installed. Models, results and the log stay.' }), h('div', { class: 'form-actions' }, removeBtn));

  const parts = [h('div', { class: 'update-part' }, mainCard), jobCard, resultCard, modelCard, converterCard, testCard, guideCard, unitCard, logCard, removeCard];
  const root = h('div', { class: 'account scroll-view' }, h('div', { class: 'state-block' }, h('span', { class: 'spinner' }), h('p', { text: 'Loading' })));
  const problem = h('p');
  const trouble = h('div', { class: 'state-block is-error' }, icon('warn', 'big'), problem,
    h('div', { class: 'state-actions' }, button('Try again', { icon: 'restart', onClick: () => loop() })));
  container.append(root);

  function card(title, ...content) {
    return h('div', { class: 'update-part', hidden: true }, h('div', { class: 'card stack' }, h('h2', { text: title }), content));
  }

  function draw(node, key, build) {
    const text = JSON.stringify(key);
    if (drawn.get(node) === text) return;
    drawn.set(node, text);
    const content = build();
    node.hidden = Array.isArray(content) ? !content.some(Boolean) : !content;
    replace(node, content);
  }

  const usable = (node) => Boolean(node) && root.contains(node) && !node.disabled && !node.closest('[hidden]');

  /** What had the keyboard focus is gone: go on with what does the same now, or with the heading. */
  function refocus(before) {
    const here = document.activeElement;
    if (dead || usable(here) || (here !== document.body && !root.contains(here))) return;
    const key = before?.dataset?.key;
    const same = usable(before) ? before : key && Array.from(root.querySelectorAll('[data-key]')).find((node) => node.dataset.key === key);
    (usable(same) ? same : heading).focus();
  }

  // --- doing something ---

  /** POST, and show the answer. Rejects when it did not work. */
  async function send(path, body = {}) {
    turn += 1;
    said = null;
    let next;
    try {
      next = await api.post(path, body, within(ACT_MS));
    } finally {
      turn += 1;
    }
    if (dead) return;
    if (next && next.state) take(next);
    else await refresh();
  }

  /** A button: the question if there is one, then the request. */
  async function act(btn, path, question = null, body = () => (question ? { confirm: true } : {})) {
    if (question && !(await confirmDialog(question(doc)))) {
      refocus(btn);
      return false;
    }
    let worked = false;
    await busy(btn, async () => {
      try {
        await send(path, body());
        worked = true;
      } catch (err) {
        if (!dead) toastError(err);
      }
    });
    if (!dead) refocus(btn);
    return worked;
  }

  async function cancelSetup() {
    const request = requestOf(doc);
    if (!(await act(cancelBtn, '/api/gpu/off')) || dead) return;
    said = cancelled(request);
    render();
    if (usable(mainSwitch.input)) mainSwitch.input.focus();
  }

  // --- parts ---

  function step(row) {
    const sign = { done: () => icon('check'), now: () => h('span', { class: 'spinner small' }) }[row.state];
    return h('li', { class: ['update-step', `is-${row.state}`], 'aria-current': row.state === 'now' ? 'step' : null },
      h('span', { class: 'update-sign' }, sign ? sign() : null),
      h('span', null, row.state === 'done' ? h('span', { class: 'sr-only', text: 'Done: ' }) : null, row.label));
  }

  function show(node, visible) {
    node.hidden = !visible;
  }

  function renderMain() {
    const setup = doc.state === 'setting_up';
    const working = isBusy(doc);
    const can = doc.can_switch && !doc.locked && ['off', 'on', 'running', 'paused'].includes(doc.state);
    show(preview, doc.preview);
    const now = stateOf(doc, state.version);
    const untried = doc.preview && doc.state !== 'unavailable'; // there it cannot be tried at all
    draw(status, [now, doc.help, deviceText(doc), facts(doc), untried], () => [
      notice({ ...now, detail: doc.help }),
      paragraph(deviceText(doc)),
      untried ? paragraph(PREVIEW) : null,
      facts(doc).length && doc.state !== 'unavailable' ? factList(facts(doc)) : null]);
    draw(steps, [working, setupSteps(doc), phaseText(doc)], () => {
      if (!working) return null;
      const rows = setupSteps(doc);
      return rows.length ? h('ol', { class: 'update-steps' }, rows.map(step))
        : h('p', { class: 'update-restart' }, h('span', { class: 'spinner small' }), phaseText(doc));
    });
    const count = amount(doc.progress);
    show(barRow, count);
    if (count) {
      bar.max = count.max;
      bar.value = count.value;
      bar.setAttribute('aria-label', phaseText(doc));
      barText.textContent = count.text;
    }
    draw(result, [ending()], () => (ending() ? notice(ending()) : null));
    const request = requestOf(doc);
    setupHint.textContent = `You can close this page. ${request === 'on' ? 'The setup' : 'This'} goes on without it.`;
    cancelLabel.textContent = request === 'on' ? 'Cancel the setup' : request ? 'Cancel' : 'Turn off';
    show(setupHint, setup);
    show(cancelBtn, setup);
    show(mainSwitch.node, can);
    show(pauseSwitch.node, isOn(doc));
    show(stopRow, isOn(doc));
    show(offBtn, (isOn(doc) || doc.connected) && !setup && !(can && isOn(doc)));
    show(offHint, isOn(doc));
    show(allowBtn, doc.state === 'halted' && !doc.locked && (!doc.offer || offers('clear-halt')));
    if (mainSwitch.input.getAttribute('aria-busy') !== 'true') mainSwitch.set(isOn(doc));
    if (pauseSwitch.input.getAttribute('aria-busy') !== 'true') pauseSwitch.set(doc.state === 'paused');
    draw(ended, [doc.locked && isOn(doc)], () => (doc.locked && isOn(doc)
      ? paragraph(`Use GPU is locked on ${place(doc)}. You can turn it off here, but not on again.`) : null));
  }

  /** How the last thing ended, or what was cancelled here: then the computer itself only says that it is off. */
  const ending = () => outcome(doc) || (said && !isBusy(doc) ? said : null);

  /** The host names what it understands; for anything else there is no button. */
  const offers = (verb) => !doc.locked && Boolean(doc.offer) && listOf(doc.offer.verbs).includes(verb);
  /** Downloads, tests and removals: one at a time, and not while something keeps Use GPU away. */
  const ready = () => !isBusy(doc) && !['halted', 'unavailable'].includes(doc.state);

  function jobRow(job) {
    const key = `${job.program}/${job.id}`;
    if (jobRows.has(key)) return jobRows.get(key);
    const title = h('strong', { class: 'gpu-name' });
    const badge = h('span', { class: 'badge' });
    const line = h('p', { class: 'hint' });
    const meter = h('progress', { class: 'gpu-bar' });
    const numbers = h('div');
    const metrics = h('details', { class: 'advanced' }, h('summary', { text: 'Numbers' }), numbers);
    const cancel = button('Cancel', { icon: 'close', cls: 'small', onClick: () => act(cancel, `/api/gpu/jobs/${encodeURIComponent(job.program)}/${encodeURIComponent(job.id)}/cancel`,
      () => ({
        title: 'Cancel this job?', message: `${title.textContent} ends now and cannot go on later.`, confirmLabel: 'Cancel the job', cancelLabel: 'Keep it', danger: true,
      }), () => ({})) });
    const row = {
      node: h('li', { class: 'gpu-row' }, h('div', { class: 'gpu-row-head' }, title, badge), line, meter, metrics, cancel),
      update(next) {
        const name = jobTitle(next);
        title.textContent = name;
        cancel.setAttribute('aria-label', `Cancel: ${name}`);
        meter.setAttribute('aria-label', `Progress: ${name}`);
        badge.textContent = jobState(next);
        badge.className = `badge ${{ running: 'badge-program', paused: 'badge-memory', done: 'badge-user', failed: 'badge-off' }[next.state] || ''}`;
        const when = jobEnded(next) && next.finished_at ? `Ended ${clockTime(next.finished_at)}.` : '';
        line.textContent = [next.program_name ? `For ${next.program_name}.` : '', jobLine(next), when].filter(Boolean).join(' ');
        show(meter, !jobEnded(next) && next.steps > 0);
        if (next.steps > 0) {
          meter.max = next.steps;
          meter.value = Math.min(next.step || 0, next.steps);
        }
        const rows = metricRows(next.metrics);
        show(metrics, rows.length);
        draw(numbers, rows, () => factList(rows));
        show(cancel, !jobEnded(next));
      },
    };
    jobRows.set(key, row);
    return row;
  }

  /** The rows in their order. They are only moved when that changes: moving one takes its focus away. */
  function arrange(list, rows) {
    const nodes = rows.map((row) => row.node);
    const now = Array.from(list.children);
    if (now.length !== nodes.length || nodes.some((node, n) => node !== now[n])) replace(list, nodes);
  }

  function renderJobs() {
    const jobs = sortJobs(listOf(doc.jobs));
    const keep = new Set(jobs.map((job) => `${job.program}/${job.id}`));
    for (const key of Array.from(jobRows.keys())) if (!keep.has(key)) jobRows.delete(key);
    const rows = jobs.map(jobRow);
    rows.forEach((row, n) => row.update(jobs[n]));
    arrange(jobList, rows);
    show(noJobs, !jobs.length);
    show(jobCard, jobs.length || isOn(doc));
  }

  function renderResults() {
    const results = listOf(workspace?.results);
    show(resultCard, results.length);
    const mayAdd = listOf(doc.tools).includes('gpu_ollama_add');
    draw(resultList, [results, mayAdd], () => h('ul', { class: 'gpu-list' }, results.map((item) => {
      const add = forOllama(item) && mayAdd ? button('Add to Ollama', {
        cls: 'small',
        onClick: async () => {
          const sent = await askForOllama(item, doc, (name) => send('/api/gpu/ollama', { program: item.program, model: item.id, name, confirm: true }));
          if (dead) return;
          if (sent) toast('The model is being added to Ollama.', { kind: 'ok' });
          refocus(add);
        },
      }) : null;
      if (add) {
        add.dataset.key = `ollama ${item.program}/${item.id}`;
        add.setAttribute('aria-label', `Add ${item.id} to Ollama`);
      }
      return h('li', { class: 'gpu-row' }, h('div', { class: 'gpu-row-head' }, h('strong', { class: 'gpu-name', text: item.id }), add),
        h('p', { class: 'hint', text: [resultKind(item), item.model ? `from ${item.model}` : '', resultSize(item), item.program_name].filter(Boolean).join(' · ') }));
    })));
  }

  function renderModels() {
    const models = listOf(doc.offer?.models);
    const may = ready() && doc.offer?.installed;
    const shownModels = models.filter((model) => model.installed || offers('model-add'));
    show(modelCard, shownModels.length && doc.state !== 'unavailable');
    draw(modelList, [shownModels, may, offers('model-add'), offers('model-remove')], () => [
      may ? null : paragraph(isBusy(doc) ? 'Wait until the current step has finished.' : 'You can download models once Use GPU has been turned on.', 'hint'),
      h('ul', { class: 'gpu-list' }, shownModels.map((model) => {
        const change = (add) => {
          const btn = button(add ? 'Download' : 'Remove', {
            icon: add ? 'download' : 'trash', cls: 'small',
            onClick: () => act(btn, '/api/gpu/models', (d) => (add ? addModelQuestion : removeModelQuestion)(model, d), () => ({ name: model.name, add, confirm: true })),
          });
          btn.dataset.key = `model ${model.name}`;
          btn.setAttribute('aria-label', `${add ? 'Download' : 'Remove'} ${model.title}`);
          return btn;
        };
        return h('li', { class: 'gpu-row' },
          h('div', { class: 'gpu-row-head' }, h('strong', { class: 'gpu-name', text: model.title }),
            model.installed ? h('span', { class: 'badge badge-user', text: 'Downloaded' }) : null,
            may && offers(model.installed ? 'model-remove' : 'model-add') ? change(!model.installed) : null),
          h('p', { class: 'hint', text: modelLine(model) }));
      }))]);
  }

  function renderTools() {
    const offer = doc.offer || {};
    const test = lastTest(doc);
    show(testCard, test || offer.installed);
    draw(testText, [testResult(doc, fullTime(test?.at))], () => notice(testResult(doc, fullTime(test?.at))));
    show(testBtn, ready() && offer.installed && offers('test'));
    const has = Boolean(offer.converter_installed);
    show(converterCard, doc.state !== 'unavailable' && offer.installed && (has || (offers('converter-add') && listOf(offer.converter).length)));
    converterText.textContent = has ? 'The converter is installed. Programs can turn trained models into files for Ollama.'
      : 'Turns a trained model into one file that Ollama and other programs can run. You need it only for that.';
    show(converterBtn, !has && ready());
    show(removeCard, doc.state === 'off' && ready() && offer.installed && offers('remove-install'));
  }

  function renderGuide() {
    const rows = guideRows(doc.guide);
    show(guideCard, rows.length && doc.state !== 'unavailable');
    draw(guideBox, rows, () => [paragraph(GUIDE_TEXT, 'hint'),
      h('div', { class: 'gpu-table', tabIndex: 0, role: 'region', 'aria-label': 'Settings that fit on this computer' }, h('table', null,
        h('thead', null, h('tr', null, GUIDE_HEAD.map((text) => h('th', { scope: 'col', text })))),
        h('tbody', null, rows.map(([first, ...cells]) => h('tr', null, h('th', { scope: 'row', text: first }), cells.map((text) => h('td', { text }))))))),
      h('p', { class: 'hint', text: 'If a job needs too much memory, use fewer examples at once first, then shorter examples. Keep some examples apart to test with, and stop when the test gets worse while the training still gets better.' })]);
  }

  function unitRow(unit) {
    if (unitRows.has(unit.id)) return unitRows.get(unit.id);
    let stored = '';
    let name = unit.name;
    const input = h('input', { type: 'text', inputmode: 'decimal', autocomplete: 'off', placeholder: 'none', class: 'gpu-hours' });
    const label = h('label', { class: 'gpu-name' });
    input.id = nextId('gpu-hours');
    label.htmlFor = input.id;
    const line = h('p', { class: 'hint', id: nextId('gpu-used') });
    const error = h('p', { class: 'field-error', role: 'alert', id: nextId('gpu-hours-error') });
    input.setAttribute('aria-describedby', `${line.id} ${error.id}`);
    const save = button('Save', { icon: 'check', cls: 'small', type: 'submit' });
    const form = h('form', { class: 'gpu-hours-row', novalidate: true }, label, input, h('span', { class: 'hint', text: 'hours in 7 days' }), save);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const wanted = readHours(input.value);
      error.textContent = wanted.problem || '';
      if (wanted.problem) {
        input.focus();
        return;
      }
      try {
        await busy(save, () => api.put(`/api/gpu/units/${encodeURIComponent(unit.id)}`, { hours: wanted.hours }, within(ACT_MS)));
        unitTurn += 1;
        if (dead) return;
        stored = wanted.hours == null ? '' : String(wanted.hours);
        input.value = stored;
        toast(`GPU hours of ${name} saved.`, { kind: 'ok' });
        await loadUnits();
      } catch (err) {
        if (!dead) error.textContent = errorText(err);
      }
      refocus(save);
    });
    const row = {
      node: h('li', { class: 'gpu-row' }, form, line, error),
      update(next) {
        name = next.name;
        label.textContent = name;
        save.setAttribute('aria-label', `Save the GPU hours of ${name}`);
        line.textContent = unitLine(next);
        const value = next.hours == null ? '' : String(next.hours);
        // what somebody is typing stays
        if (input.value === stored && document.activeElement !== input) input.value = value;
        stored = value;
      },
    };
    unitRows.set(unit.id, row);
    return row;
  }

  function renderUnits() {
    const list = units || [];
    show(unitCard, list.length && (doc.state !== 'unavailable' || doc.connected));
    for (const id of Array.from(unitRows.keys())) if (!list.some((unit) => unit.id === id)) unitRows.delete(id);
    const rows = list.map(unitRow);
    rows.forEach((row, n) => row.update(list[n]));
    arrange(unitList, rows);
  }

  // --- what is loaded besides ---

  async function loadUnits() {
    unitTurn += 1;
    const mine = unitTurn;
    let next = units;
    try {
      next = listOf(await api.get('/api/gpu/units', within(ANSWER_MS)), 'units');
    } catch (err) {
      if (err.status === 404) next = null; // a server without units
    }
    if (dead || mine !== unitTurn) return;
    units = next;
    keepingFocus(renderUnits);
  }

  async function loadWorkspace() {
    try {
      workspace = await api.get('/api/gpu/workspace', within(ANSWER_MS));
    } catch {
      return; // the results stay as they were; the next change asks again
    }
    if (!dead) keepingFocus(renderResults);
  }

  async function loadLog() {
    if (!logFold.open || dead) return;
    try {
      const entries = listOf(await api.get('/api/gpu/log', within(ANSWER_MS)), 'entries');
      if (dead) return;
      draw(logList, entries, () => (entries.length ? h('ul', { class: 'gpu-list gpu-log' }, entries.map((entry) => h('li', null,
        h('time', { class: 'muted', text: clockTime(entry.at), title: fullTime(entry.at) }),
        h('span', { text: [entry.text, entry.who ? `(${entry.who})` : ''].filter(Boolean).join(' ') })))) : paragraph('Nothing has happened yet.', 'hint')));
    } catch (err) {
      if (!dead) draw(logList, errorText(err), () => paragraph(errorText(err), 'hint'));
    }
  }

  /** Results and the log only change with these. */
  function loadExtras() {
    const key = JSON.stringify([doc.state, doc.progress?.phase, lastTest(doc)?.at, listOf(doc.jobs).map((job) => [job.id, job.state])]);
    if (key === extrasFor) return;
    extrasFor = key;
    if (doc.state !== 'unavailable') loadWorkspace();
    loadLog();
  }

  // --- keeping it current ---

  function keepingFocus(change) {
    const focused = root.contains(document.activeElement) ? document.activeElement : null;
    change();
    if (focused) refocus(focused);
  }

  function render() {
    if (dead || !doc) return;
    if (root.firstChild !== spoken) replace(root, spoken, parts);
    show(logCard, doc.state !== 'unavailable');
    keepingFocus(() => {
      renderMain();
      renderJobs();
      renderResults();
      renderModels();
      renderTools();
      renderGuide();
      renderUnits();
    });
    const end = ending();
    const text = phaseText(doc) || (end ? `${end.title}. ${end.text}`.trim() : stateOf(doc).title);
    if (spoken.textContent !== text) spoken.textContent = text;
  }

  function take(next) {
    const before = doc;
    const wasHere = before?.state === 'setting_up' && [heading, cancelBtn].includes(document.activeElement);
    doc = next;
    if (!['off', 'setting_up'].includes(doc.state)) said = null;
    render();
    if (wasHere && doc.state !== 'setting_up') { // the setup has ended while somebody waited for it
      const target = isOn(doc) ? mainSwitch.input : result;
      if (usable(target)) target.focus();
    }
    if (!before || isBusy(before) !== isBusy(doc)) schedule();
    loadExtras();
    loadUnits(); // the time of a job that runs, and units that were renamed or deleted elsewhere
  }

  function schedule() {
    window.clearTimeout(timer);
    if (!dead) timer = window.setTimeout(loop, doc && isBusy(doc) ? ACTIVE_MS : IDLE_MS);
  }

  async function refresh() {
    const mine = turn;
    const next = await api.get('/api/gpu', within(ANSWER_MS));
    if (dead || mine !== turn) return; // something was changed meanwhile, and its answer is newer
    if (!next || !next.state) throw new Error('The answer of Cybertron broke off. Try again.');
    take(next);
  }

  async function loop() {
    window.clearTimeout(timer);
    try {
      await refresh();
    } catch (err) {
      if (dead) return;
      if (!doc) { // later the page itself shows that the connection is gone
        problem.textContent = errorText(err);
        if (root.firstChild !== trouble) replace(root, trouble);
      }
    }
    schedule();
  }

  const offEvent = on('gpu', () => {
    window.clearTimeout(eventTimer);
    eventTimer = window.setTimeout(() => refresh().catch(() => {}), EVENT_MS); // the next poll tries again
  });
  const offResync = on('resync', () => refresh().catch(() => {}));

  loop();
  return {
    destroy() {
      dead = true;
      offEvent();
      offResync();
      window.clearTimeout(timer);
      window.clearTimeout(eventTimer);
    },
  };
}
