// Routines tab: scheduled prompts (SPEC §5 "Routines", schedule grammar from §4.7).

import { api, listOf, unwrap, errorText } from '../api.js';
import { add, h, button, icon, clear, replace, relTime, ago, fullTime, busy } from '../dom.js';
import { confirmDialog, toast, toastError } from '../modal.js';
import { withInfo } from '../feature-toggle.js';
import { SWITCH_INFO } from '../switch-texts.js';

const EXAMPLES = [
  ['every 30m', 'Every 30 minutes'],
  ['every 2h', 'Every 2 hours'],
  ['every 1d', 'Once a day'],
  ['0 9 * * 1-5', 'Weekdays at 09:00'],
  ['*/15 8-18 * * *', 'Every 15 min, 08–18h'],
  ['0 7 * * 1', 'Mondays at 07:00'],
];

const EVERY_RE = /^every\s+([1-9]\d{0,4})\s*(m|h|d)$/i;
const CRON_FIELD_RE = /^(\*|\d+(-\d+)?)(\/\d+)?(,(\*|\d+(-\d+)?)(\/\d+)?)*$/;

/** Client-side sanity check; the server has the final word. Returns an error string or ''. */
export function scheduleProblem(text) {
  const value = String(text || '').trim();
  if (!value) return 'A schedule is required.';
  if (/^every\b/i.test(value)) {
    return EVERY_RE.test(value) ? '' : 'Use "every <number>m", "h" or "d", e.g. every 30m.';
  }
  const fields = value.split(/\s+/);
  if (fields.length !== 5) return 'Cron needs 5 fields: minute hour day-of-month month day-of-week.';
  return fields.every((f) => CRON_FIELD_RE.test(f)) ? '' : 'Cron fields may use numbers, *, lists (1,2), ranges (1-5) and steps (*/15).';
}

export function mountRoutines(container, programId) {
  const id = Number(programId);
  let routines = [];
  let selected = null; // routine id, 'new', or null
  let destroyed = false;
  let dirty = false;

  const listEl = h('ul', { class: 'routine-list' });
  const newBtn = button('New routine', { icon: 'plus', cls: 'block', onClick: () => choose('new') });
  const main = h('div', { class: 'routine-main' });
  const root = h('section', { class: 'routines' },
    h('div', { class: 'routine-side' }, h('div', { class: 'side-pad' }, newBtn), listEl),
    main);
  add(container, root);

  function renderList() {
    clear(listEl);
    for (const routine of routines) {
      const state = !routine.enabled ? 'off' : routine.last_status === 'error' ? 'error' : 'on';
      add(listEl, h('li', null, h('button', {
        type: 'button',
        class: ['routine-item', selected === routine.id ? 'is-active' : '', `rs-${state}`],
        onClick: () => choose(routine.id),
      },
      h('span', { class: 'routine-row' }, h('span', { class: 'dot' }), h('span', { class: 'routine-name', text: routine.name || 'Untitled' })),
      h('code', { class: 'routine-sched', text: routine.schedule }),
      h('span', { class: 'muted small', text: !routine.enabled
        ? 'Disabled'
        : routine.next_run_at ? `Next ${relTime(routine.next_run_at)}` : 'Not scheduled' }))));
    }
  }

  function emptyState() {
    replace(main, h('div', { class: 'state-block' }, icon('clock', 'big'),
      h('h2', { text: routines.length ? 'Select a routine' : 'No routines yet' }),
      h('p', { class: 'muted', text: 'A routine sends this program a prompt on a schedule: a morning scan, an hourly inbox check, a nightly report.' }),
      routines.length ? null : button('Create a routine', { icon: 'plus', cls: 'primary', onClick: () => choose('new') })));
  }

  function editor(routine) {
    const isNew = routine == null;
    const draft = isNew ? { name: '', schedule: 'every 1d', prompt: '', enabled: true } : { ...routine };
    dirty = false;
    const mark = () => {
      dirty = true;
      saveBtn.disabled = false;
    };
    const name = h('input', { type: 'text', value: draft.name, placeholder: 'Morning scan', maxLength: 80, onInput: mark });
    const schedule = h('input', { type: 'text', value: draft.schedule, placeholder: '0 9 * * 1-5', spellcheck: false, autocomplete: 'off', class: 'mono', onInput: () => {
      mark();
      checkSchedule();
    } });
    const schedError = h('p', { class: 'field-error', role: 'alert' });
    const prompt = h('textarea', { rows: 8, value: draft.prompt, placeholder: 'Check the build dashboard. If anything failed overnight, summarise the failures and write them to ~/reports/builds.md.', onInput: mark });
    const enabled = h('input', { type: 'checkbox', checked: draft.enabled !== false, onChange: mark });
    const saveBtn = button(isNew ? 'Create routine' : 'Save', { icon: 'check', cls: 'primary', type: 'submit' });
    saveBtn.disabled = !isNew;
    const runBtn = isNew ? null : button('Run now', { icon: 'play', cls: 'warn' });
    const delBtn = isNew ? null : button('Delete', { icon: 'trash', cls: 'ghost danger' });

    function checkSchedule() {
      const problem = scheduleProblem(schedule.value);
      schedError.textContent = problem;
      return !problem;
    }

    const form = h('form', { class: 'routine-form stack', novalidate: true },
      h('header', { class: 'form-head' },
        h('h2', { text: isNew ? 'New routine' : draft.name || 'Routine' }),
        h('div', { class: 'form-actions' }, runBtn, delBtn, saveBtn)),
      isNew ? null : h('dl', { class: 'facts' },
        h('div', null, h('dt', { text: 'Last run' }), h('dd', { text: routine.last_run_at ? ago(routine.last_run_at) : 'Never', title: fullTime(routine.last_run_at) })),
        h('div', null, h('dt', { text: 'Last result' }), h('dd', { class: routine.last_status === 'error' ? 'error-text' : routine.last_status === 'ok' ? 'ok-text' : '', text: (routine.last_status || '—').toUpperCase() })),
        h('div', null, h('dt', { text: 'Next run' }), h('dd', { text: routine.enabled && routine.next_run_at ? relTime(routine.next_run_at) : '—', title: fullTime(routine.next_run_at) }))),
      h('label', { class: 'field' }, h('span', { class: 'label', text: 'Name' }), name),
      h('div', { class: 'field' },
        h('label', { class: 'label', for: 'routine-schedule', text: 'Schedule' }),
        schedule,
        schedError,
        h('div', { class: 'chips', role: 'group', 'aria-label': 'Schedule examples' },
          EXAMPLES.map(([value, label]) => h('button', {
            type: 'button', class: 'chip', title: label,
            onClick: () => {
              schedule.value = value;
              mark();
              checkSchedule();
            },
          }, h('code', { text: value }), h('span', { text: label })))),
        h('p', { class: 'hint', text: 'Either "every N m|h|d" or 5-field cron (minute hour day month weekday) in the grid VM\'s time zone. Routines are skipped while the program is paused or the kill switch is on.' })),
      h('label', { class: 'field' }, h('span', { class: 'label', text: 'Prompt' }), prompt),
      withInfo(h('label', { class: 'toggle-row' },
        h('span', { class: 'switch' }, enabled, h('span', { class: 'switch-track' })),
        h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: 'Enabled' }))), 'Enabled', SWITCH_INFO.routine));
    schedule.id = 'routine-schedule';

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!name.value.trim()) {
        toast('Give the routine a name.', { kind: 'error' });
        name.focus();
        return;
      }
      if (!checkSchedule()) {
        schedule.focus();
        return;
      }
      if (!prompt.value.trim()) {
        toast('The prompt is empty.', { kind: 'error' });
        prompt.focus();
        return;
      }
      const body = { name: name.value.trim(), schedule: schedule.value.trim(), prompt: prompt.value, enabled: enabled.checked };
      try {
        const res = await busy(saveBtn, () => (isNew
          ? api.post(`/api/programs/${id}/routines`, body)
          : api.put(`/api/routines/${routine.id}`, body)));
        dirty = false;
        const saved = unwrap(res, 'routine');
        await load(saved && saved.id != null ? saved.id : isNew ? null : routine.id);
        toast(isNew ? 'Routine created.' : 'Routine saved.', { kind: 'ok' });
      } catch (err) {
        toastError(err, 'Save failed');
      }
    });
    runBtn?.addEventListener('click', async () => {
      if (dirty) {
        toast('Save your changes first; Run now uses the saved routine.', { kind: 'info' });
        return;
      }
      try {
        await busy(runBtn, () => api.post(`/api/routines/${routine.id}/run`));
        toast(`${routine.name} started. Follow it in the chat.`, { kind: 'ok' });
        await load(routine.id); // last run / next run changed
      } catch (err) {
        toastError(err, 'Could not run the routine');
      }
    });
    delBtn?.addEventListener('click', async () => {
      const yes = await confirmDialog({ title: 'Delete routine', message: `Delete "${routine.name}"?`, confirmLabel: 'Delete', danger: true });
      if (!yes) return;
      try {
        await busy(delBtn, () => api.del(`/api/routines/${routine.id}`));
        dirty = false;
        await load(null);
        toast('Routine deleted.', { kind: 'ok' });
      } catch (err) {
        toastError(err, 'Delete failed');
      }
    });

    replace(main, form);
    if (isNew) name.focus();
  }

  function confirmDiscard() {
    if (!dirty) return true;
    return confirmDialog({
      title: 'Unsaved changes',
      message: 'Discard your changes to this routine?',
      confirmLabel: 'Discard',
      cancelLabel: 'Keep editing',
      danger: true,
    });
  }

  async function choose(next) {
    if (next === selected && next !== 'new') return;
    if (!(await confirmDiscard())) return;
    selected = next;
    dirty = false;
    renderList();
    if (selected === 'new') editor(null);
    else {
      const routine = routines.find((r) => r.id === selected);
      if (routine) editor(routine);
      else emptyState();
    }
  }

  async function load(selectId, { quiet = false } = {}) {
    try {
      const res = await api.get(`/api/programs/${id}/routines`);
      if (destroyed) return;
      routines = listOf(res, 'routines').slice().sort((a, b) => a.id - b.id);
    } catch (err) {
      if (destroyed || quiet) return;
      replace(main, h('div', { class: 'state-block is-error' }, icon('warn', 'big'),
        h('p', { class: 'error-text', text: errorText(err) }),
        button('Retry', { icon: 'restart', onClick: () => load(selectId) })));
      return;
    }
    if (selectId !== undefined) selected = selectId;
    if (selected !== 'new' && !routines.some((r) => r.id === selected)) selected = routines.length ? routines[0].id : null;
    renderList();
    // A quiet refresh only updates the list so it never steals focus from the form.
    if (selected === 'new' || (quiet && main.contains(document.activeElement))) return;
    const routine = routines.find((r) => r.id === selected);
    if (routine) editor(routine);
    else emptyState();
  }

  replace(main, h('div', { class: 'state-block' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading routines…' })));
  load();
  // next/last run times move on their own; refresh quietly while nothing is being edited.
  const timer = window.setInterval(() => {
    if (!dirty && selected !== 'new' && !document.hidden) load(undefined, { quiet: true });
  }, 30000);

  return {
    canLeave: confirmDiscard,
    destroy() {
      destroyed = true;
      window.clearInterval(timer);
      root.remove();
    },
  };
}
