// Settings > Storage: turns the answers of /api/storage (SPEC 4.3) into what is shown. No DOM here, so tests can
// run it under Node. Sizes are written with size() of dom.js, as on the About tab.

import { size } from './dom.js';

const count = (n) => Number(n || 0).toLocaleString('en-US');
const things = (n, one, many = `${one}s`) => `${count(n)} ${n === 1 ? one : many}`;

/** ['Ada', 'Ben', 'Cy'] → 'Ada, Ben and Cy' */
export function names(list) {
  return list.length < 2 ? list.join('') : `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`;
}

export const GIVE_BACK = 'Give back empty space now';
export const COMPUTER_NOTE = 'Cleaning up makes room inside Cybertron. It does not by itself make Cybertron take less space on your computer.';
export const CLEAN_NOTE = 'Remove old pictures and the details of old tool steps. Conversations and brain files are never removed here. To start a conversation from the beginning, use "Reset conversation" on the program\'s page.';

// --- the information behind each toggle ---------------------------------------------------------

/** Every toggle of the page has all three parts. `converted`: of the data file. */
export function toggleInfo(converted) {
  return {
    auto: {
      name: 'Give back empty space automatically',
      does: 'When something is deleted, Cybertron\'s data file keeps the empty space. With this on, Cybertron gives that space back to the disk by itself.',
      changes: `Cybertron tidies its data file in small steps when no program is working: after a clean-up, when nothing is going on, and before the backup of an upgrade. Nothing you stored is changed.${
        converted ? '' : ` On this grid it starts only after you have pressed "${GIVE_BACK}" once.`}`,
      undo: `Switch it off at any time. There is nothing to restore. You can still press "${GIVE_BACK}".`,
    },
    limit: {
      name: 'Limit stored tool details',
      does: 'Keeps the details of tool steps (what a tool was asked and what it answered) below the size you choose, for each program.',
      changes: 'When a program goes over the limit, the details of its oldest tool steps are removed by themselves. Each step stays in the chat with its first lines. Your messages, the programs\' answers and their brain files are never touched.',
      undo: 'Switch it off to stop it. Details that were already removed cannot be brought back.',
    },
  };
}

export const NOT_ACTIVE = {
  title: 'Cybertron does not give empty space back by itself yet',
  text: `Press "${GIVE_BACK}" once. The first time takes a few minutes. After that, it happens by itself in small steps.`,
  textOff: `Press "${GIVE_BACK}" once. The first time takes a few minutes. After that, it is done in small steps.`,
};

// --- what there is --------------------------------------------------------------------------------

const homeOf = (p) => (p.home ? p.home.home + p.home.temp : 0);
const historyOf = (p) => p.text + p.details + p.mind + p.approvals;
const storedOf = (p) => historyOf(p) + p.pictures + p.attached; // in the data file
const totalOf = (p) => storedOf(p) + p.brain + p.imports + homeOf(p);

const atLeast = (more, text) => (more ? `more than ${text}` : text);

/** One row of the table: what its cells say, and its parts. */
export function programRow(p) {
  const home = p.home ? atLeast(p.home.more, size(homeOf(p))) : 'not measured';
  return {
    id: p.id,
    name: p.name,
    cells: [size(historyOf(p)), size(p.pictures), size(p.attached), home, atLeast(!p.home || p.home.more, size(totalOf(p)))],
    parts: [
      ['Conversation text', size(p.text + p.approvals)],
      ['Details of tool steps', `${size(p.details)} (${things(p.details_count, 'step')})`],
      ['What the program currently keeps in mind', size(p.mind)],
      ['Pictures from tools', things(p.pictures_count, 'picture')],
      ['Pictures you attached', things(p.attached_count, 'picture')],
      ['Brain files', size(p.brain + p.imports)],
      ['Home folder: browser', p.home ? size(p.home.browser) : 'not measured'],
      ['Home folder: inbox', p.home ? size(p.home.inbox) : 'not measured'],
      ['Home folder: everything else', p.home ? size(Math.max(homeOf(p) - p.home.browser - p.home.inbox, 0)) : 'not measured'],
    ],
  };
}

export const COLUMNS = ['Program', 'History and tool details', 'Pictures from tools', 'Pictures you attached', 'Home folder', 'Total'];

const fileBytes = (s) => s.database.bytes + s.database.wal_bytes;

export function summary(s) {
  const free = s.disk.free_bytes == null ? '' : ` ${size(s.disk.free_bytes)} ${/^1 /.test(size(s.disk.free_bytes)) ? 'is' : 'are'} free on Cybertron's disk.`;
  const m = s.measured;
  if (!m) return `Cybertron's main data file takes ${size(fileBytes(s))}.${free}`;
  const outside = m.programs.reduce((sum, p) => sum + p.brain + p.imports + homeOf(p), 0) + m.shared_brain;
  const more = m.programs.some((p) => !p.home || p.home.more);
  return `Cybertron's data uses ${more ? 'more than' : 'about'} ${size(fileBytes(s) + s.copies.previous_bytes + s.copies.replaced_bytes + outside)}.${free}`;
}

/** What is not in the table: [name, value], and a note where one is needed. */
export function restRows(s) {
  const rows = [];
  if (s.measured) {
    const stored = s.measured.programs.reduce((sum, p) => sum + storedOf(p), 0);
    rows.push(['Everything else in the main data file', size(Math.max(s.database.bytes - s.database.free_bytes - stored, 0))]);
    rows.push(['Shared brain files', size(s.measured.shared_brain)]);
  }
  rows.push(['Empty space in the main data file', size(s.database.free_bytes)]);
  if (s.copies.previous_bytes) {
    rows.push(['The copy from before the last upgrade', size(s.copies.previous_bytes), 'It is replaced at the next upgrade.']);
  }
  if (s.copies.replaced_bytes) {
    rows.push(['Data that an upgrade put aside when it went back', size(s.copies.replaced_bytes)]);
  }
  return rows;
}

export function emptySpace(s) {
  const d = s.database;
  if (!d.worth_it) {
    return d.free_bytes < 1e6 ? 'There is no empty space to give back.'
      : `About ${size(d.free_bytes)} of the ${size(d.bytes)} that Cybertron's main data file takes is empty space. That is little, and new data will use it.`;
  }
  return `About ${size(d.free_bytes)} of the ${size(d.bytes)} that Cybertron's main data file takes is empty space left behind by deleted data.`;
}

export function technical(s) {
  const exact = (n) => `${count(n)} bytes`;
  const d = s.database;
  return [
    ['Database file (grid.db)', exact(d.bytes)],
    ['Free pages in it', exact(d.free_bytes)],
    ['Write-ahead file (grid.db-wal)', exact(d.wal_bytes)],
    ['Incremental vacuum', d.converted ? 'on' : 'off, until the first full compaction'],
    ['Copy from before the last upgrade (previous.db)', exact(s.copies.previous_bytes)],
    ['Free on the disk', s.disk.free_bytes == null ? 'unknown' : exact(s.disk.free_bytes)],
  ];
}

// --- a job ------------------------------------------------------------------------------------------

const PHASES = {
  starting: 'Starting',
  removing: 'Removing old pictures and details',
  steps: 'Giving empty space back to the disk',
  copying: 'Copying the data file without its empty space',
  finishing: 'Finishing',
};

function duration(seconds) {
  if (seconds < 60) return things(seconds, 'second');
  return things(Math.floor(seconds / 60), 'minute');
}

/** {title, text, percent (null: nobody knows), stoppable, say}. `say` changes when it is worth announcing. */
export function jobText(job) {
  const title = job.kind === 'limit' && job.phase === 'removing' ? 'Removing old details of tool steps' : PHASES[job.phase] || PHASES.starting;
  const known = ['removing', 'steps'].includes(job.phase) && job.total > 0;
  const percent = known ? Math.min(100, Math.floor((100 * job.done) / job.total)) : null;
  const quarter = known ? Math.floor(percent / 25) * 25 : 0;
  let text = '';
  if (job.stopping) text = 'Stopping…';
  else if (job.phase === 'copying') text = `Until this is done, nothing can be changed and programs start no new work. So far: ${duration(job.seconds)}.`;
  else if (job.phase === 'finishing') text = 'Everything works again. This last part goes on by itself, and you can close this page.';
  else if (known) text = `${percent} % done. You can close this page; it goes on.`;
  return { title, text, percent, stoppable: job.stoppable && !job.stopping, say: job.stopping ? 'Stopping' : quarter ? `${title}: ${quarter} %` : title };
}

const NOTHING_LOST = 'Nothing you stored was lost.';
const ENDED = {
  stopped: ['info', 'Stopped', ''],
  busy: ['info', 'Ended, because a program started to work', ''],
  upgrade: ['info', 'Ended, because of an upgrade', ''],
  write: ['warn', 'Ended, because something else had to be stored', 'That can be a login or the kill switch.'],
  time: ['warn', 'Ended, because it took too long', ''],
  space: ['warn', 'Ended, because there was too little free disk space', 'Cleaning up first makes the need smaller.'],
  reader: ['warn', 'Ended, because the data file was being read', 'Try again in a moment.'],
  failed: ['error', 'This did not work', 'Try again. If it happens again, the log of the server says why.'],
};

function compactResult(r, s) {
  if (r.outcome === 'done') {
    const text = r.freed > 0 ? `${size(r.freed)} ${/^1 /.test(size(r.freed)) ? 'was' : 'were'} given back to the disk. The main data file now takes ${size(r.bytes_after)}.`
      : 'There was no empty space to give back.';
    const later = r.mode === 'full' && s.settings.auto ? ' From now on Cybertron gives empty space back by itself.' : '';
    return { kind: 'ok', title: 'Done', lines: [text + later] };
  }
  const [kind, title, hint] = ENDED[r.outcome] || ENDED.failed;
  const given = r.freed > 0 ? `${size(r.freed)} had been given back by then.` : '';
  return { kind, title, lines: [[given, NOTHING_LOST, hint].filter(Boolean).join(' ')] };
}

const NEXT = {
  little: 'That is little, so it stays in Cybertron\'s data file and new data will use it.',
  automatic: 'Cybertron gives that space back to the disk as soon as no program is working.',
  steps: 'Cybertron is now giving that space back to the disk.',
  full: 'Cybertron is now tidying its data file. This takes a few minutes.',
  stays: `It is still empty space inside Cybertron's data file. To give it back to the disk, press "${GIVE_BACK}".`,
};

/** What was removed, e.g. '12 pictures from tool steps, the details of 3 tool steps'. */
function removed(what) {
  return [
    what.pictures.count ? things(what.pictures.count, 'picture from tool steps', 'pictures from tool steps') : '',
    what.details.count ? `the details of ${things(what.details.count, 'tool step')}` : '',
    what.attached.count ? things(what.attached.count, 'picture you attached', 'pictures you attached') : '',
  ].filter(Boolean);
}

function removalResult(r, followed) {
  const skipped = r.skipped || [];
  const list = removed(r.removed);
  const lines = [];
  if (r.outcome === 'failed') return { kind: 'error', title: ENDED.failed[1], lines: [ENDED.failed[2]] };
  if (list.length) {
    lines.push(`Removed: ${names(list)}. About ${size(r.freed)} is no longer in use.`);
    // once the space has been given back, the block about that says so
    if (r.next === 'not_now') lines.push(`The space was not given back to the disk: ${r.reason} Press "${GIVE_BACK}" later.`);
    else if (!followed && NEXT[r.next]) lines.push(NEXT[r.next]);
  } else {
    lines.push('Nothing was removed.');
  }
  if (r.outcome === 'changed') lines.push('Conversations changed in the meantime, so the rest was left alone. Clean up again to go on.');
  if (skipped.length) {
    const one = skipped.length === 1;
    lines.push(`${names(skipped)} ${one ? 'has' : 'have'} unfinished work (working, waiting for your answer, or paused), so nothing more of theirs was removed. ${
      r.kind === 'limit' ? `The limit applies to ${one ? 'it' : 'them'} from the next tool steps on.` : `Clean up again when ${one ? 'it has' : 'they have'} finished.`}`);
  }
  const title = { done: 'Done', stopped: 'Stopped', upgrade: ENDED.upgrade[1], changed: 'Done in part' }[r.outcome] || 'Done';
  return { kind: r.outcome === 'done' ? 'ok' : 'info', title, lines };
}

/** The blocks that stay until the next job: [{key, kind, title, lines}]. */
export function resultBlocks(s) {
  const results = s.results || [];
  const compacted = results.some((r) => r.kind === 'compact' && r.mode !== 'finish' && r.outcome === 'done');
  return results.filter((r) => r.kind !== 'compact' || r.mode !== 'finish' || r.outcome !== 'done').map((r) => ({
    key: r.id, ...(r.kind === 'compact' ? compactResult(r, s) : removalResult(r, compacted)),
  }));
}

// --- cleaning up -------------------------------------------------------------------------------------

export const AGES = [[30, '30 days'], [90, '90 days'], [180, '180 days'], [365, '1 year']];
const ageText = (days) => (AGES.find(([n]) => n === days) || [days, `${days} days`])[1];

export const CHOICES = [
  { what: 'details', days: 90, label: 'The details of tool steps', age: 'How old the details of tool steps have to be',
    hint: 'What a tool was asked and what it answered. Each step stays in the chat with its first lines.' },
  { what: 'pictures', days: 90, label: 'Pictures from tool steps', age: 'How old pictures from tool steps have to be',
    hint: 'Screenshots and pictures a program looked at.' },
  { what: 'attached', days: 365, label: 'Pictures you attached', age: 'How old pictures you attached have to be',
    hint: 'They disappear from the chat. A picture a program is still working with stays, and so does the program\'s own copy in its inbox folder.' },
];

/** The last choice of the dialog: {fixed, hint}. */
export function compactChoice(s) {
  if (s.database.converted && s.settings.auto) return { fixed: true, hint: 'Happens by itself afterwards, as soon as no program is working.' };
  return { fixed: false, hint: `Makes Cybertron's main data file smaller. Nothing is removed.${
    s.database.converted ? '' : ' The first time this takes a few minutes, and nothing can be changed meanwhile.'}` };
}

export const FULL_RUN = {
  title: `${GIVE_BACK}?`,
  lead: 'The first time, this takes a few minutes.',
  text: 'For most of that time nothing can be changed: no messages, no approvals, no settings, and programs start no new work. Nothing is removed. You can stop it during that time.',
};

const busyNote = (programs, then) => {
  const busy = programs.filter((p) => p.busy).map((p) => p.name);
  return busy.length ? `${names(busy)} ${busy.length === 1 ? 'has' : 'have'} unfinished work now. ${then}` : '';
};

/** The confirmation of a clean-up: {title, points, text, after}; points is empty when nothing is that old. */
export function cleanupQuestion(plan, compact, s) {
  const t = plan.totals;
  const days = plan.choice;
  const points = [
    t.pictures.count ? `${things(t.pictures.count, 'picture')} from tool steps older than ${ageText(days.pictures)} (screenshots and pictures programs looked at).` : '',
    t.details.count ? `The details of ${things(t.details.count, 'tool step')} older than ${ageText(days.details)}. Each step stays in the chat with its first lines.` : '',
    t.attached.count ? `${things(t.attached.count, 'picture')} you attached more than ${ageText(days.attached)} ago. They disappear from the chat.` : '',
  ].filter(Boolean);
  return {
    title: points.length ? 'Remove these for good?' : 'Nothing to remove',
    points,
    text: points.length
      ? `About ${size(plan.bytes)} becomes free inside Cybertron. Your messages, the programs' answers and their brain files are not touched. This cannot be undone.`
      : `Nothing of what you chose is that old.${compact ? ' To give empty space back, tick only that choice.' : ''}`,
    busy: busyNote(plan.programs, 'Nothing of theirs is removed unless that has finished.'),
    after: points.length && compact && !s.database.converted
      ? 'Afterwards, if no program is working then, Cybertron tidies its data file for a few minutes. For most of that time nothing can be changed and programs start no new work. You can stop it in Settings > Storage.' : '',
  };
}

export const REFRESHED = 'The numbers were refreshed. Look at them again.';

// --- the limit -----------------------------------------------------------------------------------------

export const LIMITS_MB = [50, 100, 250, 500];

export function limitQuestion(plan) {
  const mb = plan.choice.limit_mb;
  const n = plan.totals.details.count;
  const who = names(plan.programs.map((p) => p.name));
  return {
    title: `Keep at most ${mb} MB of tool details for each program?`,
    now: n ? `The details of about ${things(n, 'old tool step')} of ${who} are removed (about ${size(plan.bytes)}).` : 'No program is over this limit, so nothing is removed.',
    later: `When a program goes over ${mb} MB, the details of its oldest tool steps are removed by themselves, without asking again.`,
    text: 'Removed details cannot be brought back. Your messages and the programs\' answers are never touched.',
    busy: busyNote(plan.programs, 'Their old details are removed while they go on working.'),
  };
}
