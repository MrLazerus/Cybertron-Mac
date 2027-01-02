// Settings > Flight recorder, and the Timeline tab of a program (SPEC section 13.1).

import { api, withQuery } from '../api.js';
import { h, add, replace, button, icon, bytes, clockTime, fullTime, debounce } from '../dom.js';
import { act, confirmDialog, toastError } from '../modal.js';
import { field, nextId, segmented } from '../forms.js';
import { getProgram, programList, scope } from '../store.js';
import { empty, loaded, page, toggle } from './common.js';
import {
  KINDS, SPEEDS, detailRows, eventFacts, filterEvents, iconOf, isProblem, merged, outcomeText, replayDelay, runFacts,
} from './recorder-model.js';
import { syslogCard } from './syslog.js';

const nameOf = (id) => (getProgram(id) ? getProgram(id).name : 'A deleted program');

function eventRow(event, { showProgram = false } = {}) {
  const rows = detailRows(event);
  const head = [
    h('span', { class: 'rec-icon' }, icon(iconOf(event.kind))),
    h('span', { class: 'rec-what' },
      h('span', { class: 'rec-title', text: event.title }),
      h('span', { class: 'rec-facts', text: [showProgram && event.program_id ? nameOf(event.program_id) : '', ...eventFacts(event)].filter(Boolean).join(' · ') })),
    h('time', { class: 'rec-time', dateTime: event.at, title: fullTime(event.at), text: clockTime(event.at) }),
  ];
  return h('li', { class: ['rec-event', isProblem(event) ? 'is-problem' : ''], dataset: { id: event.id } },
    rows.length
      ? h('details', { class: 'rec-details' }, h('summary', { class: 'rec-line' }, head),
        h('dl', { class: 'rec-rows' }, rows.map(([label, text]) => [h('dt', { text: label }), h('dd', { text })])))
      : h('div', { class: 'rec-line' }, head));
}

/** The timeline of one run, or of all runs of a chain between programs. Returns {node, destroy}. */
function timeline({ runId = null, chainId = null, onBack, onChain }) {
  const live = scope();
  const node = h('section', { class: 'card stack' });
  let events = [];
  let run = null;
  let kind = '';
  let problems = false;
  let shown = null; // while replaying: how many events are visible
  let timer = 0;
  let alive = true;
  let more = false;
  let speed = '4';
  let reading = false;
  let again = false;

  const title = h('h2', { tabIndex: -1, text: chainId ? 'Programs working together' : 'Run' });
  const facts = h('p', { class: 'hint' });
  const problem = h('p', { class: 'rec-error', hidden: true });
  const list = h('ol', { class: 'rec-events' });
  const none = h('p', { class: 'hint', hidden: true, text: 'Nothing here with this filter.' });
  const note = h('p', { class: 'hint', role: 'status', hidden: true });
  const kindSelect = h('select', { 'aria-label': 'Show' }, KINDS.map(([value, text]) => h('option', { value, text })));
  const onlyBad = h('input', { type: 'checkbox', id: nextId('rec-bad') });
  const chainBtn = button('Show the whole chain', { icon: 'link', cls: 'small', onClick: () => onChain(run.chain_id) });
  chainBtn.hidden = true;

  const replayBtn = button('Replay', { icon: 'play', cls: 'small', onClick: () => (shown == null ? startReplay() : endReplay()) });
  const pauseBtn = button('Play', { icon: 'play', iconOnly: true, cls: 'small', onClick: () => (timer ? pause() : play()) });
  const stepBtn = button('Next step', { icon: 'chevron', iconOnly: true, cls: 'small', onClick: () => { pause(); show(shown + 1); } });
  const slider = h('input', { type: 'range', min: 1, class: 'rec-slider', 'aria-label': 'Position in the recording' });
  const position = h('span', { class: 'rec-position', role: 'status' });
  const bar = h('div', { class: 'rec-replay', hidden: true }, h('p', { class: 'hint', text: 'Replay only shows what was recorded. Nothing is run again.' }),
    h('div', { class: 'rec-controls' }, pauseBtn, stepBtn, slider, position, segmented('Speed', SPEEDS, speed, (value) => { speed = value; }).node));

  const visible = () => filterEvents(events, kind, problems);
  function draw() {
    const rows = visible();
    const open = new Set(Array.from(list.querySelectorAll('details[open]')).map((d) => d.parentNode.dataset.id));
    const upTo = shown == null ? rows : rows.slice(0, shown);
    const at = list.contains(document.activeElement) ? document.activeElement.closest('li')?.dataset.id : null;
    replace(list, upTo.map((event) => eventRow(event, { showProgram: Boolean(chainId) })));
    if (at) Array.from(list.children).find((item) => item.dataset.id === at)?.querySelector('summary')?.focus({ preventScroll: true });
    for (const item of list.children) if (open.has(item.dataset.id)) item.querySelector('details').open = true;
    none.hidden = rows.length > 0;
    replayBtn.disabled = shown == null && rows.length < 2;
  }
  function show(wanted) {
    const rows = visible();
    shown = Math.max(1, Math.min(rows.length, wanted));
    slider.max = String(rows.length);
    slider.value = String(shown);
    position.textContent = `${shown} of ${rows.length}`;
    draw();
    for (const item of list.children) item.classList.toggle('is-now', item === list.lastElementChild);
    list.lastElementChild?.scrollIntoView({ block: 'nearest' });
    stepBtn.disabled = shown >= rows.length;
  }
  function setPlaying(on) {
    replace(pauseBtn, icon(on ? 'pause' : 'play'));
    pauseBtn.setAttribute('aria-label', on ? 'Pause' : 'Play');
    pauseBtn.title = on ? 'Pause' : 'Play';
  }
  function pause() {
    window.clearTimeout(timer);
    timer = 0;
    setPlaying(false);
  }
  function play() {
    const rows = visible();
    if (shown >= rows.length) show(1);
    setPlaying(true);
    const next = () => {
      if (!alive || shown >= rows.length) {
        pause();
        return;
      }
      timer = window.setTimeout(() => {
        show(shown + 1);
        next();
      }, replayDelay(rows[shown - 1], rows[shown], speed));
    };
    next();
  }
  function startReplay() {
    bar.hidden = false;
    replayBtn.querySelector('.btn-label').textContent = 'End replay';
    show(1);
    play();
  }
  function endReplay() {
    pause();
    shown = null;
    bar.hidden = true;
    replayBtn.querySelector('.btn-label').textContent = 'Replay';
    draw();
  }
  slider.addEventListener('input', () => {
    pause();
    show(Number(slider.value));
  });
  const filterChanged = () => {
    kind = kindSelect.value;
    problems = onlyBad.checked;
    if (shown != null) endReplay();
    draw();
  };
  kindSelect.addEventListener('change', filterChanged);
  onlyBad.addEventListener('change', filterChanged);

  function header(runs) {
    if (chainId) {
      facts.textContent = `${runs.length} runs of ${new Set(runs.map((r) => r.program_id)).size} programs, in the order things happened.`;
      return;
    }
    title.textContent = `${nameOf(run.program_id)}: ${outcomeText(run.outcome)}`;
    facts.textContent = [clockTime(run.started_at), ...runFacts(run)].join(' · ');
    problem.textContent = run.error || '';
    problem.hidden = !run.error;
    chainBtn.hidden = !run.chain_id;
  }
  async function read() {
    if (reading) {
      again = true;
      return;
    }
    reading = true;
    try {
      do {
        again = false;
        if (chainId) {
          const data = await api.get(`/api/admin/recorder/chains/${chainId}`);
          events = data.events;
          more = data.more;
          if (alive) header(data.runs);
        } else {
          do {
            const after = events.length ? events[events.length - 1].id : 0;
            const data = await api.get(withQuery(`/api/admin/recorder/runs/${runId}`, { after }));
            run = data.run;
            events = merged(events, data.events);
            more = data.more;
          } while (more && events.length < 5000 && alive);
          if (alive) header();
        }
      } while (again && alive);
      if (!alive) return;
      note.hidden = !more;
      note.textContent = more ? 'This recording is very long. Only its first part is shown.' : '';
      if (shown == null) draw();
    } finally {
      reading = false;
    }
  }
  live.on('admin.recorder', (data) => {
    if (chainId || data.run_id === Number(runId)) read().catch(() => {});
  });
  live.on('resync', () => read().catch(() => {}));

  const slot = h('div', { class: 'stack' });
  add(node, h('div', { class: 'section-head' }, h('div', null, title, facts), h('div', { class: 'rec-controls' }, chainBtn, button('Back', { cls: 'small ghost', onClick: onBack }))), problem, slot);
  loaded(slot, read, () => [
    h('div', { class: 'rec-controls' }, kindSelect, h('label', { class: 'rec-check', for: onlyBad.id }, onlyBad, h('span', { text: 'Only problems' })), replayBtn),
    bar, list, none, note,
  ], () => alive).then(() => title.focus());
  return {
    node,
    destroy() {
      alive = false;
      window.clearTimeout(timer);
      live.dispose();
    },
  };
}

/** The list of runs with its filters; choosing one shows its timeline in the same place. */
function runsCard(programId = null) {
  const live = scope();
  const host = h('div', { class: 'rec-host' });
  let alive = true;
  let open = null;
  let rows = [];
  let more = false;
  let turn = 0;
  const filters = { program: programId, outcome: '', text: '' };

  const list = h('ul', { class: 'rec-runs' });
  const status = h('p', { class: 'hint', role: 'status' });
  const moreBtn = button('Show older runs', { cls: 'small', onClick: () => act(moreBtn, () => read(true)) });
  const search = h('input', { type: 'search', placeholder: 'A command, a file, a word', maxLength: 100, 'aria-label': 'Search in the recordings' });
  const program = h('select', { 'aria-label': 'Program' });
  const outcome = segmented('Which runs', [['', 'All'], ['problems', 'With problems']], '', (value) => {
    filters.outcome = value;
    read().catch(toastError);
  });
  function fillPrograms() {
    const was = program.value;
    replace(program, h('option', { value: '', text: 'All programs' }), programList().map((p) => h('option', { value: String(p.id), text: p.name })));
    program.value = was;
  }
  fillPrograms();
  program.addEventListener('change', () => {
    filters.program = program.value ? Number(program.value) : null;
    read().catch(toastError);
  });
  search.addEventListener('input', debounce(() => {
    filters.text = search.value.trim();
    if (alive) read().catch(toastError);
  }, 300));

  function runRow(run) {
    const bad = run.problems > 0 || ['error', 'max_steps', 'interrupted'].includes(run.outcome);
    return h('li', null, h('button', { type: 'button', class: ['rec-run', bad ? 'is-problem' : ''], dataset: { run: run.id }, onClick: () => showRun(run.id) },
      h('span', { class: 'rec-run-head' },
        h('span', { class: 'rec-title', text: programId ? outcomeText(run.outcome) : `${nameOf(run.program_id)}: ${outcomeText(run.outcome)}` }),
        run.problems ? h('span', { class: 'badge badge-off', text: run.problems === 1 ? '1 problem' : `${run.problems} problems` }) : null,
        run.chain_id ? h('span', { class: 'badge', text: 'Team' }) : null,
        h('time', { class: 'rec-time', dateTime: run.started_at, title: fullTime(run.started_at), text: clockTime(run.started_at) })),
      h('span', { class: 'rec-facts', text: runFacts(run).join(' · ') })));
  }
  function draw() {
    const focused = document.activeElement?.dataset?.run;
    replace(list, rows.map(runRow));
    if (focused) list.querySelector(`[data-run="${Number(focused)}"]`)?.focus();
    moreBtn.hidden = !more;
  }
  async function read(older = false, follow = false) {
    const mine = ++turn;
    const before = older && rows.length ? rows[rows.length - 1].id : null;
    const limit = older ? 50 : Math.min(200, Math.max(50, rows.length));
    const data = await api.get(withQuery('/api/admin/recorder/runs', { ...filters, outcome: filters.outcome || null, text: filters.text || null, before, limit }));
    if (!alive || mine !== turn) return;
    // A live update asks for at most 200. What the user has loaded below them stays.
    const last = data.runs.length ? data.runs[data.runs.length - 1].id : 0;
    const rest = !older && follow && data.more ? rows.filter((run) => run.id < last) : [];
    rows = older ? rows.concat(data.runs) : data.runs.concat(rest);
    if (!rest.length) more = data.more;
    const filtered = filters.outcome || filters.text || (!programId && filters.program);
    status.textContent = rows.length ? (data.on ? '' : 'The recorder is off. These are older recordings.')
      : filtered ? 'No run fits these filters.' : data.on ? 'No runs yet. The next message to a program shows up here.' : 'The recorder is off.';
    draw();
  }
  function close() {
    const was = open;
    open?.destroy();
    open = null;
    return was;
  }
  function showList(focusRun = null) {
    close();
    replace(host, card);
    read().then(() => list.querySelector(`[data-run="${Number(focusRun)}"]`)?.focus()).catch(toastError);
  }
  function showRun(runId) {
    close();
    open = timeline({ runId, onBack: () => showList(runId), onChain: (chainId) => showChain(chainId, runId) });
    replace(host, open.node);
  }
  function showChain(chainId, runId) {
    close();
    open = timeline({ chainId, onBack: () => showRun(runId) });
    replace(host, open.node);
  }
  const card = h('section', { class: 'card stack' },
    h('div', { class: 'section-head' }, h('div', null, h('h2', { text: 'Runs' }), h('p', { class: 'hint', text: 'Choose a run to see what it did, step by step.' }))),
    h('div', { class: 'rec-controls' }, programId ? null : program, outcome.node, search), status, list, moreBtn);
  live.on('admin.recorder', debounce(() => {
    if (alive && !open) read(false, true).catch(() => {});
  }, 500));
  live.on('programs', fillPrograms);
  showList();
  return {
    node: host,
    destroy() {
      alive = false;
      close();
      live.dispose();
    },
  };
}

function changesCard() {
  const list = h('ol', { class: 'rec-events' });
  let rows = [];
  const moreBtn = button('Show older changes', { cls: 'small', onClick: () => act(moreBtn, read) });
  const none = h('p', { class: 'hint', hidden: true, text: 'No changes yet.' });
  async function read() {
    const data = await api.get(withQuery('/api/admin/recorder/changes', { before: rows.length ? rows[rows.length - 1].id : null }));
    rows = rows.concat(data.events);
    replace(list, rows.map((event) => eventRow({ ...event, title: `${event.actor || 'system'}: ${event.title}` }, { showProgram: true })));
    moreBtn.hidden = !data.more;
    none.hidden = rows.length > 0;
  }
  const slot = h('div', { class: 'stack' });
  const box = h('details', { class: 'advanced' }, h('summary', { text: 'Show changes' }), slot);
  box.addEventListener('toggle', () => {
    if (!box.open) return;
    rows = [];
    loaded(slot, read, () => [list, none, moreBtn]);
  });
  return h('section', { class: 'card stack' },
    h('div', null, h('h2', { text: 'Changes' }), h('p', { class: 'hint', text: 'Settings that were changed, rules, snapshots, and everything else outside a run.' })), box);
}

function pricesBox() {
  const slot = h('div', { class: 'stack' });
  function draw({ prices }) {
    if (!prices.length) return empty('Add a provider with a model first.');
    const lines = prices.map((entry) => {
      const input = (label, value) => h('input', { type: 'number', min: 0, step: 'any', placeholder: 'not known', value: value == null ? '' : String(value), 'aria-label': `${entry.model}, ${label}` });
      const inn = input('dollars per million tokens in', entry.price?.in);
      const out = input('dollars per million tokens out', entry.price?.out);
      return { entry, inn, out, node: h('div', { class: 'rec-price' },
        h('span', { class: 'rec-price-name' }, h('span', { class: 'mono', text: entry.model }), h('span', { class: 'hint', text: entry.provider })),
        h('label', { class: 'field' }, h('span', { class: 'hint', text: 'In' }), inn), h('label', { class: 'field' }, h('span', { class: 'hint', text: 'Out' }), out)) };
    });
    const save = button('Save prices', { cls: 'primary', onClick: () => act(save, async () => {
      const wanted = lines.map(({ entry, inn, out }) => {
        if (!inn.value && !out.value) return { provider_id: entry.provider_id, model: entry.model, price: null };
        if (!inn.value || !out.value) throw new Error(`${entry.model}: enter both prices, or none.`);
        return { provider_id: entry.provider_id, model: entry.model, price: { in: Number(inn.value), out: Number(out.value) } };
      });
      await api.put('/api/admin/recorder/prices', { prices: wanted });
    }, { success: 'Prices saved.' }) });
    return [lines.map((line) => line.node), h('div', { class: 'form-actions' }, save)];
  }
  const box = h('details', { class: 'advanced' }, h('summary', { text: 'Prices of models' }),
    h('p', { class: 'hint', text: 'Dollars per million tokens, as on the price list of the provider. For a model on your own computer enter 0. Cybertron does not know prices by itself; without them it says "cost not known". A new price counts from now on.' }), slot);
  box.addEventListener('toggle', () => {
    if (box.open) loaded(slot, () => api.get('/api/admin/recorder/prices'), draw);
  });
  return box;
}

function settingsCard() {
  const slot = h('div', { class: 'stack' });
  const put = (body) => api.put('/api/admin/recorder/settings', body);
  function draw({ settings, limits, usage }) {
    const use = h('p', { class: 'hint', role: 'status' });
    const showUse = (u) => {
      use.textContent = `${u.events.toLocaleString('en-US')} events, ${bytes(u.bytes)}${u.oldest ? `, the oldest from ${clockTime(u.oldest)}` : ''}.`;
    };
    showUse(usage);
    const onOff = toggle({
      title: 'Record what programs do',
      hint: 'Every model call, tool use, file change and approval, with its time and cost.',
      info: [
        'Cybertron keeps a timeline of every run, so that you can find out later why something happened.',
        'It is stored on this grid only. Secrets that Cybertron knows, and texts that look like keys, are replaced before anything is stored. A password that somebody typed into a chat as an ordinary word cannot be recognized.',
        'To undo it, switch it off. What was recorded stays until it is too old, or until you clear it. Snapshots and rules keep working.',
      ],
      value: settings.on,
      confirm: { title: 'Turn on the flight recorder?', message: 'Cybertron will keep a timeline of every run on this grid.' },
      save: async (on) => showUse((await put({ on })).usage),
    });
    const days = h('input', { type: 'number', min: limits.days[0], max: limits.days[1], value: String(settings.days) });
    const size = h('input', { type: 'number', min: limits.max_mb[0], max: limits.max_mb[1], value: String(settings.max_mb) });
    const save = button('Save', { cls: 'primary', onClick: () => act(save, async () => {
      showUse((await put({ days: Number(days.value), max_mb: Number(size.value) })).usage);
    }, { success: 'Saved.' }) });
    const clearBtn = button('Clear all recordings', { icon: 'trash', cls: 'ghost danger', onClick: async () => {
      if (!(await confirmDialog({ title: 'Clear all recordings?', message: 'The timelines of all runs so far are deleted. Chats, files and the audit log stay.', confirmLabel: 'Clear', danger: true }))) return;
      await act(clearBtn, async () => {
        await api.post('/api/admin/recorder/clear');
        showUse((await api.get('/api/admin/recorder/settings')).usage);
      }, { success: 'The recordings are deleted.' });
    } });
    return [onOff.node, h('div', { class: 'rec-limits' },
      field('Keep for (days)', days, { hint: `${limits.days[0]} to ${limits.days[1]}` }),
      field('Use at most (MB)', size, { hint: `${limits.max_mb[0]} to ${limits.max_mb[1]}. The oldest events go first.` })),
    use, h('div', { class: 'form-actions' }, clearBtn, save), pricesBox()];
  }
  loaded(slot, () => api.get('/api/admin/recorder/settings'), draw);
  return h('section', { class: 'card stack' }, h('h2', { text: 'Recorder settings' }), slot);
}

export function mountRecorder(container) {
  const runs = runsCard();
  const syslog = syslogCard();
  replace(container, page('Flight recorder', 'What every program did, step by step, and what it took.', runs.node, changesCard(), settingsCard(), syslog.node));
  return {
    destroy() {
      runs.destroy();
      syslog.destroy();
      replace(container);
    },
  };
}

/** The same for one program: its tab in the program view. */
export function mountProgramTimeline(container, programId) {
  const runs = runsCard(Number(programId));
  replace(container, page('Timeline', 'What this program did, step by step.', runs.node));
  return {
    destroy() {
      runs.destroy();
      replace(container);
    },
  };
}
