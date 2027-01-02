// Settings > Storage (SPEC 5): what takes up space, giving empty space back, cleaning up, and the limit for stored
// tool details. Everything is built once and a poll only replaces texts, so that it closes no ⓘ and takes the
// focus from nobody. What is said comes from ../storage-texts.js.

import { api, errorText } from '../api.js';
import { h, add, ago, button, busy, clear, icon, replace } from '../dom.js';
import { nextId } from '../forms.js';
import { infoToggle } from '../info.js';
import { openModal, toastError } from '../modal.js';
import { on, programList } from '../store.js';
import {
  AGES, CHOICES, CLEAN_NOTE, COLUMNS, COMPUTER_NOTE, FULL_RUN, GIVE_BACK, LIMITS_MB, NOT_ACTIVE, REFRESHED, cleanupQuestion, compactChoice,
  emptySpace, jobText, limitQuestion, programRow, restRows, resultBlocks, summary, technical, toggleInfo,
} from '../storage-texts.js';

const ACTIVE_MS = 1000;
const IDLE_MS = 10000;
const ANSWER_MS = 20000;
const COUNT_MS = 3 * 60 * 1000; // a preview reads every tool card that is old enough
const within = (ms) => ({ signal: AbortSignal.timeout(ms) });

const ICONS = { ok: 'check', info: 'info', warn: 'warn', error: 'warn' };

/** Only when it changes: a screen reader reads a text that is written again. */
function say(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

const counted = (err) => (err.name === 'TimeoutError' || !err.status ? 'There was no answer in time. Nothing was removed. Try again.' : errorText(err));

/** After something was sent that may have begun although nobody answered. */
const unanswered = (err) => (err.status ? errorText(err) : 'There was no answer. It may have started all the same: close this window and look.');

/** An answer whose end is missing is null. */
function whole(answer, key) {
  if (!answer?.[key]) throw new Error('The answer of the Grid broke off.');
  return answer;
}

/** What every dialog of this page has. heard: read out when the question replaces what was there. */
function dialogParts() {
  const heard = h('p', { class: 'sr-only', role: 'status' });
  const lead = h('p', { class: 'modal-text', id: nextId('storage-lead') });
  const note = h('p', { class: 'hint', role: 'status' });
  const error = h('p', { class: 'field-error', role: 'alert' });
  const cancel = button('Cancel', { cls: 'ghost' });
  return { lead, note, error, cancel, heard };
}

/** "Give back empty space now?" before the one-time full run. Resolves with true or false. */
function confirmFullRun() {
  return new Promise((resolve) => {
    let yes = false;
    const { lead, cancel } = dialogParts();
    lead.textContent = FULL_RUN.lead;
    const ok = button('Start', { cls: 'primary' });
    const modal = openModal({
      title: FULL_RUN.title, cls: 'modal-sm', describedBy: lead.id, actions: [cancel, ok],
      body: h('div', { class: 'stack' }, lead, h('p', { text: FULL_RUN.text })), onClose: () => resolve(yes),
    });
    cancel.addEventListener('click', () => modal.close());
    ok.addEventListener('click', () => {
      yes = true;
      modal.close();
    });
    cancel.focus();
  });
}

/** The size limit: counts first, then asks. Resolves with the new status, or null when nothing was changed. */
function askForLimit(megabytes, switchesOn) {
  return new Promise((resolve) => {
    let started = null;
    let plan = null;
    let sending = false;
    const gone = new AbortController();
    const { lead, note, error, cancel, heard } = dialogParts();
    const points = h('dl', { class: 'storage-points' });
    const text = h('p');
    const ok = button(switchesOn ? 'Switch on' : 'Lower the limit', { cls: 'danger solid', disabled: true });
    const modal = openModal({
      title: 'Limit stored tool details', cls: 'modal-sm is-danger storage-modal', describedBy: lead.id, guard: () => !sending, actions: [cancel, ok],
      body: h('div', { class: 'stack' }, lead, points, text, note, error, heard),
      onClose: () => {
        gone.abort();
        resolve(started);
      },
    });
    async function look(again) {
      ok.disabled = true;
      error.textContent = '';
      say(note, 'Counting what would be removed…');
      try {
        plan = whole(await api.post('/api/storage/preview', { limit_mb: megabytes }, { signal: AbortSignal.any([gone.signal, AbortSignal.timeout(COUNT_MS)]) }), 'plan');
      } catch (err) {
        if (gone.signal.aborted) return;
        say(note, '');
        error.textContent = counted(err);
        return;
      }
      const q = limitQuestion(plan);
      modal.setTitle(q.title);
      lead.textContent = q.text;
      replace(points, h('dt', { text: 'Now' }), h('dd', { text: q.now }), h('dt', { text: 'From now on' }), h('dd', { text: q.later }));
      text.textContent = q.busy;
      say(note, again ? REFRESHED : '');
      heard.textContent = [q.title, q.now, q.later, q.text, q.busy].filter(Boolean).join(' ');
      ok.disabled = false;
    }
    cancel.addEventListener('click', () => modal.close());
    ok.addEventListener('click', async () => {
      let again = false;
      await busy(ok, async () => {
        sending = true;
        cancel.disabled = true;
        error.textContent = '';
        try {
          started = whole(await api.post('/api/storage/limit', { plan: plan.plan }, within(ANSWER_MS)), 'database');
        } catch (err) {
          again = err.data?.code === 'plan_gone';
          if (!again) error.textContent = unanswered(err);
        }
        sending = false;
        cancel.disabled = false;
      });
      if (started) {
        modal.close();
        return;
      }
      cancel.focus();
      if (again) await look(true);
    });
    cancel.focus();
    look(false);
  });
}

/** Choose, look at what would go, and only then remove it. Resolves with the new status, or null. */
function askForCleanup(status) {
  return new Promise((resolve) => {
    let started = null;
    let plan = null;
    let sending = false;
    let counting = null; // AbortController of the preview that is running
    const compact = compactChoice(status);
    const { lead, note, error, cancel, heard } = dialogParts();

    // --- what to remove ---
    const rows = CHOICES.map((choice) => {
      const hint = h('p', { class: 'hint', id: nextId('clean-hint'), text: choice.hint });
      const box = h('input', { type: 'checkbox', 'aria-describedby': hint.id });
      const age = h('select', { 'aria-label': choice.age }, AGES.map(([days, text]) => h('option', { value: String(days), text })));
      age.value = String(choice.days);
      box.addEventListener('change', sync);
      return { choice, box, age, node: h('div', { class: 'clean-choice' },
        h('div', { class: 'clean-line' }, h('label', { class: 'clean-label' }, box, h('span', { text: choice.label })),
          h('span', { class: 'clean-age' }, h('span', { text: 'older than' }), age)), hint) };
    });
    const spaceHint = h('p', { class: 'hint', id: nextId('clean-hint'), text: compact.hint });
    const space = h('input', { type: 'checkbox', checked: compact.fixed, disabled: compact.fixed, 'aria-describedby': spaceHint.id });
    space.addEventListener('change', sync);
    const all = h('input', { type: 'checkbox', checked: true });
    const programs = programList().map((program) => {
      const box = h('input', { type: 'checkbox', checked: true });
      box.addEventListener('change', sync);
      return { id: program.id, box, node: h('li', null, h('label', { class: 'audience-program' }, box, h('span', { text: program.name }))) };
    });
    const list = h('ul', { class: 'audience-list', role: 'group', 'aria-label': 'Programs', hidden: true }, programs.map((p) => p.node));
    all.addEventListener('change', sync);
    const form = h('div', { class: 'stack' },
      h('fieldset', { class: 'clean-group' }, h('legend', { class: 'label', text: 'What to remove' }), rows.map((r) => r.node)),
      h('fieldset', { class: 'clean-group' }, h('legend', { class: 'label', text: 'For which programs' }),
        h('label', { class: 'audience-all' }, all, h('span', { text: 'All programs' })), list),
      h('fieldset', { class: 'clean-group' }, h('legend', { class: 'label', text: 'Afterwards' }),
        h('div', { class: 'clean-choice' }, h('label', { class: 'clean-label' }, space, h('span', { text: 'Give the empty space back to the disk' })), spaceHint)));

    // --- the question ---
    const points = h('ul', { class: 'update-points' });
    const text = h('p');
    const more = h('p');
    const question = h('div', { class: 'stack', hidden: true }, lead, points, text, more);

    const back = button('Back', { cls: 'ghost' });
    const next = button('Preview', { cls: 'primary' });
    const ok = button('Remove', { icon: 'trash', cls: 'danger solid' });
    back.hidden = ok.hidden = true;
    const modal = openModal({
      title: 'Clean up', cls: 'modal-sm storage-modal', guard: () => !sending, actions: [cancel, back, next, ok],
      body: h('div', { class: 'stack' }, form, question, note, error, heard),
      onClose: () => {
        counting?.abort();
        resolve(started);
      },
    });

    const ticked = () => rows.filter((r) => r.box.checked);
    const onlySpace = () => !ticked().length && space.checked && !compact.fixed;
    const chosen = () => (all.checked ? null : programs.filter((p) => p.box.checked).map((p) => p.id));
    function sync() {
      list.hidden = all.checked;
      const ready = onlySpace() || (ticked().length > 0 && (all.checked || chosen().length > 0));
      next.disabled = !ready || Boolean(counting);
      next.querySelector('.btn-label').textContent = onlySpace() ? 'Continue' : 'Preview';
    }

    function show(asks, title, danger = false) {
      form.hidden = asks;
      question.hidden = back.hidden = !asks;
      next.hidden = asks;
      modal.setTitle(title);
      modal.dialog.classList.toggle('is-danger', danger);
      if (asks) modal.dialog.setAttribute('aria-describedby', lead.id);
      else modal.dialog.removeAttribute('aria-describedby');
      modal.body.scrollTop = 0;
    }

    function ask() {
      if (!plan) { // only the empty space
        show(true, FULL_RUN.title);
        lead.textContent = status.database.converted ? 'Nothing is removed. This goes on in small steps, and you can stop it.' : FULL_RUN.lead;
        clear(points);
        text.textContent = status.database.converted ? '' : FULL_RUN.text;
        more.textContent = '';
        ok.querySelector('.btn-label').textContent = 'Start';
        ok.hidden = false;
        heard.textContent = [FULL_RUN.title, lead.textContent, text.textContent].filter(Boolean).join(' ');
        return;
      }
      const q = cleanupQuestion(plan, space.checked && !compact.fixed, status);
      show(true, q.title, q.points.length > 0);
      lead.textContent = q.text;
      replace(points, q.points.map((point) => h('li', { text: point })));
      text.textContent = q.points.length ? q.busy : '';
      more.textContent = q.after;
      ok.querySelector('.btn-label').textContent = 'Remove';
      ok.hidden = !q.points.length;
      heard.textContent = [q.title, ...q.points, q.text, text.textContent, q.after].filter(Boolean).join(' ');
    }

    /** Count, and show the question. again: the numbers that were shown are not true any more. */
    async function look(again) {
      counting = new AbortController();
      const mine = counting;
      error.textContent = '';
      say(note, 'Counting what would be removed…');
      next.disabled = ok.disabled = back.disabled = true;
      cancel.focus();
      try {
        const body = { days: Object.fromEntries(ticked().map((r) => [r.choice.what, Number(r.age.value)])), programs: chosen() };
        plan = whole(await api.post('/api/storage/preview', body, { signal: AbortSignal.any([mine.signal, AbortSignal.timeout(COUNT_MS)]) }), 'plan');
      } catch (err) {
        if (mine.signal.aborted) return;
        plan = null;
        say(note, '');
        error.textContent = counted(err);
        show(false, 'Clean up');
        ok.hidden = true;
      }
      counting = null;
      ok.disabled = back.disabled = false;
      sync();
      if (!plan) {
        next.focus();
        return;
      }
      ask();
      say(note, again ? REFRESHED : '');
    }

    next.addEventListener('click', () => {
      plan = null;
      error.textContent = '';
      if (onlySpace()) {
        ask();
        cancel.focus();
      } else {
        look(false);
      }
    });
    back.addEventListener('click', () => {
      ok.hidden = true;
      say(note, '');
      error.textContent = '';
      heard.textContent = '';
      show(false, 'Clean up');
      (ticked()[0]?.box || space).focus();
    });
    cancel.addEventListener('click', () => modal.close());
    ok.addEventListener('click', async () => {
      let again = false;
      await busy(ok, async () => {
        sending = true;
        cancel.disabled = back.disabled = true;
        error.textContent = '';
        try {
          started = whole(plan
            ? await api.post('/api/storage/cleanup', { plan: plan.plan, compact: space.checked && !compact.fixed }, within(ANSWER_MS))
            : await api.post('/api/storage/compact', {}, within(ANSWER_MS)), 'database');
        } catch (err) {
          again = err.data?.code === 'plan_gone';
          if (!again) error.textContent = unanswered(err);
        }
        sending = false;
        cancel.disabled = back.disabled = false;
      });
      if (started) {
        modal.close();
        return;
      }
      cancel.focus();
      if (again) await look(true);
    });
    sync();
    rows[0].box.focus();
  });
}

export function mountStorage(container) {
  let dead = false;
  let timer = 0;
  let status = null;
  let spokenJob = ''; // what was announced last of the job that is running
  let lastResults = null; // the results on the page; null before the first answer
  let saidResults = ''; // the ids of those that were announced
  let asked = false; // this page has asked for the sizes
  let stale = false; // and they have changed since
  let telling = false; // the user has pressed "Measure again"
  let answers = 0; // to something other than a poll: a poll that was asked before is older

  const spoken = h('p', { class: 'sr-only', role: 'status' });

  // --- the job and its result ---
  const jobTitle = h('h2');
  const jobInfo = h('p');
  const jobBar = h('progress', { max: 100, 'aria-label': 'Progress' });
  const stopBtn = button('Stop', { icon: 'stop', cls: 'warn', onClick: () => stop() });
  const jobActions = h('div', { class: 'form-actions' }, stopBtn);
  const jobCard = h('div', { class: 'card stack storage-job', tabIndex: -1, hidden: true },
    h('div', { class: 'storage-busy' }, h('span', { class: 'spinner small' }), jobTitle), jobInfo, jobBar, jobActions);
  const results = h('div', { class: 'stack storage-results', tabIndex: -1, hidden: true });

  // --- how much there is ---
  const total = h('p', { class: 'storage-total' });
  const measuredAt = h('p', { class: 'hint' });
  const measureBtn = button('Measure again', { icon: 'restart', cls: 'ghost small', onClick: () => measureNow() });
  const tableBox = h('table', { class: 'storage-table', role: 'table' });
  const rest = h('dl', { class: 'storage-rest' });
  const problem = h('p', { class: 'field-error', role: 'alert' });
  let tableKey = '';
  let cells = new Map(); // program id → {name, values: [td], parts: [dd]}

  // --- empty space ---
  const empty = h('p');
  const notActiveText = h('p');
  const notActive = h('div', { class: 'storage-notice', hidden: true }, icon('warn'),
    h('div', null, h('p', { class: 'test-title', text: NOT_ACTIVE.title }), notActiveText));
  const whyNot = h('p', { class: 'hint storage-why' });
  const compactBtn = button(GIVE_BACK, { icon: 'download', onClick: () => compact() });
  const auto = infoToggle(toggleInfo(true).auto, (wanted) => put({ auto: wanted }));

  // --- cleaning up ---
  const whyNoCleaning = h('p', { class: 'hint storage-why' });
  const cleanBtn = button('Clean up…', { icon: 'trash', cls: 'primary', onClick: () => cleanup() });
  const limit = infoToggle(toggleInfo(true).limit, (wanted) => (wanted ? askAndTake(Number(limitSize.value), true) : put({ limit: false })));
  const limitSize = h('select', { id: nextId('limit') }, LIMITS_MB.map((mb) => h('option', { value: String(mb), text: `${mb} MB` })));
  let sizing = false;
  limitSize.addEventListener('change', async () => {
    if (!status.settings.limit) return; // stored only together with the confirmation
    const wanted = Number(limitSize.value);
    sizing = true;
    const done = wanted > status.settings.limit_mb ? await put({ limit_mb: wanted }) : await askAndTake(wanted, false);
    sizing = false;
    if (!done && !dead) limitSize.value = String(status.settings.limit_mb);
  });

  const facts = h('dl', { class: 'storage-rest mono' });

  const page = [spoken, jobCard, results,
    h('div', { class: 'card stack' }, h('h2', { text: 'Storage' }), total, h('p', { class: 'hint', text: COMPUTER_NOTE }),
      h('h3', { text: 'Empty space' }), empty, notActive, whyNot, h('div', { class: 'storage-actions' }, compactBtn), auto.node),
    h('div', { class: 'card stack storage-wide' }, h('h2', { text: 'What takes up space' }),
      h('div', { class: 'storage-measure' }, measuredAt, measureBtn), problem, h('div', { class: 'storage-scroll' }, tableBox), rest),
    h('div', { class: 'card stack' }, h('h2', { text: 'Clean up' }), h('p', { text: CLEAN_NOTE }), whyNoCleaning,
      h('div', { class: 'storage-actions' }, cleanBtn), limit.node,
      h('div', { class: 'field narrow' }, h('label', { class: 'label', for: limitSize.id, text: 'Limit for each program' }), limitSize)),
    h('details', { class: 'advanced storage-facts' }, h('summary', { text: 'Technical details' }), facts)];

  const failure = h('p');
  const trouble = h('div', { class: 'state-block is-error' }, icon('warn', 'big'), failure,
    h('div', { class: 'state-actions' }, button('Try again', { icon: 'restart', onClick: () => loop() })));
  const root = h('div', { class: 'account scroll-view storage' },
    h('div', { class: 'state-block' }, h('span', { class: 'spinner' }), h('p', { text: 'Loading' })));
  container.append(root);

  // --- what the page can do ---

  async function put(body) {
    try {
      take(await api.put('/api/storage/settings', body, within(ANSWER_MS)));
      return true;
    } catch (err) {
      if (!dead) {
        say(spoken, `Not changed. ${errorText(err)}`);
        toastError(err);
      }
      return false;
    }
  }

  async function askAndTake(megabytes, switchesOn) {
    const next = await askForLimit(megabytes, switchesOn);
    if (dead || !next) return false;
    take(next);
    if (next.job) focusOn(jobCard);
    return true;
  }

  async function compact() {
    if (!status.database.converted && !(await confirmFullRun())) return;
    if (dead) return;
    compactBtn.disabled = false; // it may have become impossible meanwhile; then the answer says why
    try {
      const next = await busy(compactBtn, () => api.post('/api/storage/compact', {}, within(ANSWER_MS)));
      if (dead) return;
      take(next);
      if (next?.job) focusOn(jobCard);
    } catch (err) {
      if (dead) return;
      toastError(err);
      compactBtn.focus();
    }
  }

  async function cleanup() {
    const next = await askForCleanup(status);
    if (dead) return;
    if (next) {
      take(next);
      focusOn(next.job ? jobCard : results);
    } else {
      cleanBtn.focus();
    }
  }

  async function stop() {
    try {
      take(await busy(stopBtn, () => api.post('/api/storage/stop', {}, within(ANSWER_MS))));
    } catch (err) {
      if (!dead) toastError(err);
    }
    if (!dead && stopBtn.disabled) focusOn(jobCard);
  }

  async function measure() {
    asked = true;
    stale = false;
    try {
      take(await api.post('/api/storage/measure', {}, within(ANSWER_MS)));
    } catch (err) {
      if (!dead) toastError(err);
    }
  }

  async function measureNow() {
    if (status.measuring) return; // it stays a button, so that it keeps the focus
    telling = true;
    say(spoken, 'Measuring');
    await measure();
  }

  // --- showing it ---

  function focusOn(node) {
    if (!node.hidden) node.focus();
  }

  function program(row) {
    const detail = h('tr', { role: 'row', class: 'storage-parts', id: nextId('parts'), hidden: true });
    const toggle = h('button', { type: 'button', class: 'storage-name', 'aria-expanded': 'false', 'aria-controls': detail.id },
      icon('chevron'), h('span', { text: row.name }));
    toggle.addEventListener('click', () => {
      detail.hidden = !detail.hidden;
      toggle.setAttribute('aria-expanded', String(!detail.hidden));
    });
    const values = row.cells.map((_, n) => h('td', { role: 'cell', 'data-label': COLUMNS[n + 1] }));
    const parts = row.parts.map(() => h('dd'));
    add(detail, h('td', { role: 'cell', colspan: COLUMNS.length }, h('dl', { class: 'storage-rest' },
      row.parts.map(([name], n) => h('div', null, h('dt', { text: name }), parts[n])))));
    cells.set(row.id, { values, parts });
    return [h('tr', { role: 'row' }, h('th', { scope: 'row', role: 'rowheader' }, toggle), values), detail];
  }

  function drawTable() {
    const rows = status.measured ? status.measured.programs.map(programRow) : [];
    tableBox.hidden = !rows.length;
    const key = JSON.stringify(rows.map((r) => [r.id, r.name]));
    if (key !== tableKey) { // another program, or another name
      tableKey = key;
      cells = new Map();
      replace(tableBox, h('caption', { class: 'sr-only', text: 'Space that each program uses' }),
        h('thead', { role: 'rowgroup' }, h('tr', { role: 'row' }, COLUMNS.map((name) => h('th', { scope: 'col', role: 'columnheader', text: name })))),
        h('tbody', { role: 'rowgroup' }, rows.map(program)));
    }
    for (const row of rows) {
      const found = cells.get(row.id);
      row.cells.forEach((text, n) => say(found.values[n], text));
      row.parts.forEach(([, text], n) => say(found.parts[n], text));
    }
  }

  function drawPairs(list, pairs) {
    const key = JSON.stringify(pairs);
    if (list.dataset.shown === key) return;
    list.dataset.shown = key;
    replace(list, pairs.map(([name, value, note]) => h('div', null, h('dt', { text: name }),
      h('dd', null, value, note ? h('span', { class: 'hint', text: ` ${note}` }) : null))));
  }

  function drawJob() {
    const inside = jobCard.contains(document.activeElement);
    const job = status.job;
    jobCard.hidden = !job;
    if (job) {
      const t = jobText(job);
      say(jobTitle, t.title);
      say(jobInfo, t.text);
      jobBar.hidden = t.percent == null;
      if (t.percent != null) jobBar.value = t.percent;
      jobActions.hidden = !job.stoppable;
      stopBtn.disabled = !t.stoppable;
      const text = `${job.id} ${t.say}`;
      if (text !== spokenJob) {
        spokenJob = text;
        say(spoken, t.say);
      }
      if (inside && (jobActions.hidden || stopBtn.disabled) && document.activeElement !== jobCard) jobCard.focus();
    }
    const blocks = resultBlocks(status);
    const ids = JSON.stringify(blocks);
    if (ids !== lastResults) {
      const first = lastResults === null;
      lastResults = ids;
      results.hidden = !blocks.length;
      replace(results, blocks.map((b) => h('div', { class: ['test-result', b.kind === 'info' ? '' : `is-${b.kind}`] }, icon(ICONS[b.kind]),
        h('div', null, h('h2', { class: 'test-title', text: b.title }), b.lines.map((text) => h('p', { text }))))));
      const keys = String(blocks.map((b) => b.key));
      if (!first && keys && keys !== saidResults) {
        const last = blocks[blocks.length - 1];
        say(spoken, [last.title, ...last.lines].join('. '));
      }
      saidResults = keys;
    }
    if (inside && !job) focusOn(results);
  }

  function render() {
    if (dead || !status) return;
    if (root.firstChild !== spoken) replace(root, page);
    const { database, settings, cannot, measured } = status;
    drawJob();
    say(total, summary(status));
    say(empty, emptySpace(status));
    notActive.hidden = database.converted;
    say(notActiveText, settings.auto ? NOT_ACTIVE.text : NOT_ACTIVE.textOff);
    say(whyNot, cannot.compact);
    compactBtn.disabled = Boolean(cannot.compact) || compactBtn.classList.contains('is-busy');
    compactBtn.classList.toggle('primary', !database.converted);
    const info = toggleInfo(database.converted);
    auto.update(info.auto);
    auto.set(settings.auto);
    say(whyNoCleaning, cannot.cleanup);
    cleanBtn.disabled = Boolean(cannot.cleanup);
    limit.set(settings.limit);
    limit.input.disabled = !settings.limit && Boolean(cannot.limit);
    limitSize.disabled = settings.limit && Boolean(cannot.limit);
    if (settings.limit && !sizing && document.activeElement !== limitSize) limitSize.value = String(settings.limit_mb);
    say(measuredAt, status.measuring ? 'Measuring…' : measured ? `Measured ${ago(measured.at)}.`
      : cannot.measure ? `Not measured yet. ${cannot.measure}` : 'Not measured yet.');
    measureBtn.disabled = !status.measuring && Boolean(cannot.measure);
    measureBtn.setAttribute('aria-disabled', String(status.measuring));
    if (telling && !status.measuring) {
      telling = false;
      say(spoken, status.measure_error || 'Measured');
    }
    say(problem, status.measure_error || (measured && !status.measuring ? measured.homes_error : ''));
    drawTable();
    drawPairs(rest, restRows(status));
    drawPairs(facts, technical(status));
  }

  function take(next, polled = false) {
    if (dead || !next) return;
    if (!next.database) return; // an answer that broke off
    if (!polled) answers += 1;
    // "Give back empty space now" ends a measurement: make up for it
    if (status?.measuring && !next.measuring && !next.measured && !next.measure_error) asked = false;
    if (!status) limitSize.value = String(next.settings.limit_mb);
    if (status?.job && status.job.kind !== 'compact' && next.job?.id !== status.job.id) stale = true;
    status = next;
    render();
    schedule();
    // The sizes are only counted while somebody looks at this page: once, and again after a clean-up.
    if (!status.measuring && !status.cannot.measure && !status.job && ((!status.measured && !asked) || stale)) measure();
  }

  function schedule() {
    window.clearTimeout(timer);
    if (!dead) timer = window.setTimeout(loop, status && (status.job || status.measuring) ? ACTIVE_MS : IDLE_MS);
  }

  async function loop() {
    window.clearTimeout(timer);
    const before = answers;
    try {
      const next = whole(await api.get('/api/storage', within(ANSWER_MS)), 'database');
      if (answers === before) take(next, true);
    } catch (err) {
      if (dead) return;
      if (!status) {
        failure.textContent = errorText(err);
        if (root.firstChild !== trouble) replace(root, trouble);
      }
    }
    schedule();
  }

  const offs = [on('resync', () => loop()), on('storage', () => loop())];
  loop();
  return {
    destroy() {
      dead = true;
      for (const off of offs) off();
      window.clearTimeout(timer);
    },
  };
}
