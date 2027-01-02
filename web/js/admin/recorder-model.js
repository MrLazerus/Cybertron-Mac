// Flight recorder (SPEC section 13.1): wording, filters and the replay clock. No DOM here.

export const KINDS = [
  ['', 'Everything'], ['model_call', 'Model calls'], ['tool', 'Tools'], ['file', 'Files'], ['approval', 'Approvals'],
  ['question', 'Questions'], ['rule', 'Rules'], ['snapshot', 'Snapshots'],
];
export const SPEEDS = [['1', '1x'], ['4', '4x'], ['16', '16x']];
const BAD = new Set(['error', 'denied', 'expired', 'interrupted', 'max_steps', 'failed', 'cancelled']);
const ICONS = {
  run_started: 'play', run_ended: 'stop', model_call: 'brain', tool: 'terminal', file: 'file', approval: 'hand', question: 'question',
  answer: 'question', rule: 'shield', snapshot: 'reset', trigger: 'bolt', machine: 'monitor', change: 'settings',
};
const OUTCOMES = {
  running: 'Running', done: 'Finished', stopped: 'Stopped', error: 'Failed', max_steps: 'Step limit', interrupted: 'Cut off',
};

export const iconOf = (kind) => ICONS[kind] || 'list';
export const isProblem = (event) => BAD.has(event.status);
export const outcomeText = (outcome) => OUTCOMES[outcome] || 'Ended';

/** Milliseconds in words: "340 ms", "4.2 s", "3 min 5 s", "2 h 4 min". */
export function duration(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n < 0) return '';
  if (n < 1000) return `${Math.round(n)} ms`;
  if (n < 59950) return `${(n / 1000).toFixed(1)} s`;
  const secs = Math.round(n / 1000);
  if (secs < 3600) return `${Math.floor(secs / 60)} min ${secs % 60} s`;
  return `${Math.floor(secs / 3600)} h ${Math.floor((secs % 3600) / 60)} min`;
}

/** Dollars. A run with calls of unknown price never looks cheaper than it may be. */
export function money(cost, unknown = false) {
  const n = Number(cost) || 0;
  if (unknown) return n > 0 ? `more than ${money(n)}` : 'cost not known';
  if (n === 0) return '$0';
  return n < 0.01 ? 'under $0.01' : `$${n.toFixed(2)}`;
}

export const count = (n, one, many = `${one}s`) => `${Number(n || 0).toLocaleString('en-US')} ${Number(n) === 1 ? one : many}`;

export function runMs(run, now = Date.now()) {
  const from = Date.parse(run.started_at);
  const to = run.ended_at ? Date.parse(run.ended_at) : now;
  return Number.isNaN(from) || Number.isNaN(to) ? NaN : Math.max(0, to - from);
}

/** The short facts below a run: what it took. */
export function runFacts(run, now) {
  return [
    duration(runMs(run, now)), count(run.calls, 'model call'), count(run.tools, 'tool use'),
    run.files ? count(run.files, 'file change') : '', run.approvals ? count(run.approvals, 'approval') : '',
    run.calls ? `${count(run.tokens_in + run.tokens_out, 'token')}` : '', run.calls ? money(run.cost, run.cost_unknown) : '',
  ].filter(Boolean);
}

export function eventFacts(event) {
  const detail = event.detail || {};
  return [
    event.ms ? duration(event.ms) : '',
    event.kind === 'model_call' && (event.tokens_in || event.tokens_out)
      ? `${detail.tokens_estimated ? 'about ' : ''}${count(event.tokens_in, 'token')} in, ${count(event.tokens_out, 'token')} out` : '',
    event.kind === 'model_call' && event.status === 'ok' ? money(event.cost, event.cost == null) : '',
    event.status && event.status !== 'ok' && event.kind !== 'run_ended' ? event.status : '',
  ].filter(Boolean);
}

export function filterEvents(events, kind, problemsOnly) {
  return events.filter((event) => (!kind || event.kind === kind || (kind === 'question' && event.kind === 'answer'))
    && (!problemsOnly || isProblem(event)));
}

/** Add newly read events to the known ones; the id says which are the same. */
export function merged(known, fresh) {
  const last = known.length ? known[known.length - 1].id : 0;
  return known.concat(fresh.filter((event) => event.id > last));
}

/** How long a replay waits before the next event: the recorded gap by the speed, never more than two seconds. */
export function replayDelay(previous, next, speed) {
  const gap = Date.parse(next.at) - Date.parse(previous.at);
  return Math.min(2000, Math.max(120, Number.isFinite(gap) ? gap / (Number(speed) || 1) : 120));
}

/** The details of an event as [label, text] rows. */
export function detailRows(event) {
  const detail = event.detail || {};
  const rows = [];
  const put = (label, value) => {
    if (value == null || value === '' || (Array.isArray(value) && !value.length)) return;
    rows.push([label, typeof value === 'string' ? value : Array.isArray(value) ? value.join(', ') : JSON.stringify(value, null, 2)]);
  };
  if (event.kind === 'model_call') {
    put('Provider', detail.provider);
    put('The model said', detail.said);
    put('It asked for', detail.called);
    put('Error', detail.error);
  } else if (['tool', 'file', 'approval'].includes(event.kind)) {
    for (const [key, value] of Object.entries(detail.args || {})) put(key, typeof value === 'string' ? value : JSON.stringify(value));
    put('Rule', detail.rule);
    put('Result', detail.result);
    if (detail.may_change_files) put('Files', 'A command can change files. Which ones cannot be told from the command.');
  } else {
    for (const [key, value] of Object.entries(detail)) {
      if (key !== 'what') put(key.replaceAll('_', ' '), typeof value === 'string' ? value : JSON.stringify(value));
    }
  }
  return rows;
}
