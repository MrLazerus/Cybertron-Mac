// Settings > Updates: turns the answers of /api/update (SPEC 4.3) into what is shown. No DOM here, so
// tests can run it under Node. Everything that comes from a release stays plain text.

import { size } from './dom.js';

// What the updater does, in its order.
const STEPS = [
  ['preflight', 'Check this grid'],
  ['downloading', 'Download the release'],
  ['verifying', 'Check what was downloaded'],
  ['backing_up', 'Copy the current version and the data'],
  ['installing', 'Install the new version'],
  ['checking', 'Check that the new version works'],
  ['committing', 'Finish'],
];
const GOING_BACK = ['rolling_back', 'recovering'];

const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
/** 'v1.2.3' → '1.2.3' */
export const plainVersion = (tag) => String(tag || '').replace(/^v/, '');
const wanted = (s) => s.version || plainVersion(s.tag) || 'the new version';

/** '2027-01-20T00:00:00Z' → 'Jan 20, 2027' (the day in UTC, as the release says it). */
export function day(iso) {
  const date = new Date(iso || '');
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleDateString('en-US', { timeZone: 'UTC', year: 'numeric', month: 'short', day: 'numeric' });
}

export function shortCommit(commit) {
  const found = /^([0-9a-f]{40})(-dirty)?$/.exec(commit || '');
  return found ? `${found[1].slice(0, 10)}${found[2] ? ', with local changes' : ''}` : 'unknown';
}

const PLATFORMS = { lima: 'Virtual machine on a Mac (Lima)', wsl: 'Windows (WSL)', linux: 'Ubuntu' };
export const platformName = (platform) => PLATFORMS[platform] || PLATFORMS.linux;

/** One line for each step: {label, state}, with state 'done' | 'now' | 'next' | 'failed'. */
export function progressRows(status) {
  const here = status.interrupted ? 'failed' : 'now'; // nobody is working on it any more
  if (status.state === 'unknown') return [{ label: 'The upgrade is under way, but how far it is cannot be read', state: here }];
  if (GOING_BACK.includes(status.state)) {
    return [
      { label: `The upgrade to ${wanted(status)} did not work`, state: 'failed' },
      { label: `Go back to ${status.from_version || 'the version from before'}, with the data from just before the upgrade`, state: here },
    ];
  }
  const current = STEPS.findIndex(([state]) => state === status.state);
  const rows = STEPS.map(([, label], n) => ({ label, state: n < current ? 'done' : n === current ? here : 'next' }));
  if (status.state === 'starting') rows.unshift({ label: 'Start the updater', state: 'now' });
  return rows;
}

/** The last line the installer printed, without its prefix; only while it is at work. */
export function installerLine(status) {
  if (status.state !== 'installing' && !GOING_BACK.includes(status.state)) return '';
  const lines = Array.isArray(status.lines) ? status.lines : [];
  return String(lines[lines.length - 1] || '').replace(/^\[cybertron\]\s*/, '');
}

/** How an upgrade ended: {kind: 'ok' | 'info' | 'warn' | 'error', title, text, warnings, details}, or null. */
export function resultOf(status) {
  const to = wanted(status);
  const base = { text: status.message || '', warnings: status.warnings || [], details: status.details || [] };
  switch (status.state) {
    case 'done':
      return { ...base, kind: 'ok', title: `The upgrade to ${to} is done`, text: '' };
    case 'failed':
      return { ...base, kind: 'error', title: `The upgrade to ${to} failed` };
    case 'rolled_back':
      return { ...base, kind: 'warn', title: `The upgrade to ${to} failed, and Cybertron went back to ${status.from_version || status.installed}` };
    case 'rollback_failed':
      return { ...base, kind: 'error', title: `The upgrade to ${to} failed, and so did going back` };
    case 'cancelled':
      return { ...base, kind: 'info', title: `The upgrade to ${to} was cancelled`, text: [base.text, 'Nothing was changed.'].filter(Boolean).join(' ') };
    default:
      return null;
  }
}

const UNCONFIRMED = 'Could not confirm the latest release';
/** The message without its beginning, which the title says already. */
function rest(message, start) {
  const text = String(message || '');
  const left = text.replace(start, '');
  return left === text ? text : left.charAt(0).toUpperCase() + left.slice(1);
}
const ANSWERS = {
  available: (c) => ({ kind: 'ok', title: `Version ${c.version} is available`, text: '' }),
  current: (c) => ({ kind: 'ok', title: 'Cybertron is up to date', text: `Version ${c.version} is the newest release.` }),
  older: (c) => ({ kind: 'info', title: 'There is nothing newer', text: c.message }),
  none: (c) => ({ kind: 'info', title: 'No release yet', text: c.message }),
  manual: (c) => ({ kind: 'warn', title: `Version ${c.version} has to be installed by hand`, text: rest(c.message, /^v[\d.]+ has to be installed by hand: /), manual: true }),
  no_key: (c) => ({ kind: 'warn', title: 'Releases cannot be checked on this grid', text: c.message, manual: true }),
  expired: (c) => ({ kind: 'warn', title: UNCONFIRMED, text: rest(c.message, /^Could not confirm the latest release\. /) }),
  replay: (c) => ({ kind: 'warn', title: UNCONFIRMED, text: c.message }),
  future: (c) => ({ kind: 'warn', title: UNCONFIRMED, text: c.message }),
  error: (c) => ({ kind: 'error', title: 'The check did not work', text: `${c.message} Nothing was changed.` }),
};

/** What the last check found: {kind, title, text, manual, released, validUntil, notes, tag}, or null. */
export function checkResult(check) {
  const answer = check && ANSWERS[check.outcome];
  if (!answer) return null;
  return {
    manual: false,
    ...answer(check),
    released: day(check.released_at),
    validUntil: day(check.expires_at),
    notes: ['available', 'manual'].includes(check.outcome) ? check.notes || '' : '',
    tag: check.outcome === 'available' ? check.tag : '',
  };
}

// A command of the grid machine, run from the computer that hosts it, and how to get a shell there.
const FROM_HOST = {
  lima: { where: 'in Terminal on the Mac', shell: '~/.cybertron/bin/cybertron shell', run: (c) => `~/.cybertron/bin/cybertron shell ${c}` },
  wsl: {
    where: 'in Windows PowerShell (if your distribution has another name, wsl -l -v shows it)',
    shell: 'wsl -d Cybertron -u root',
    run: (c) => `wsl -d Cybertron -u root ${c.replace(/^sudo /, '')}`,
  },
  linux: { where: 'on the grid machine', shell: '', run: (c) => c },
};

/** A command of the grid machine as it is typed where the user is: {where, command}. */
export function onHost(command, platform) {
  const host = FROM_HOST[platform] || FROM_HOST.linux;
  return { where: host.where, command: host.run(command) };
}

/** The switch that allows the Upgrade button. */
export const WEB_SWITCH = {
  title: 'Upgrades from this page',
  hint: 'Lets this page install a newer version of Cybertron.',
  info: {
    does: 'With this on, the Updates page can install the newest official version of Cybertron: it downloads it, checks that it really comes from Cybertron\'s makers, and restarts Cybertron.',
    changes: 'Switching it on installs nothing. It only allows the Upgrade button.',
    off: 'Switch it off here with one click.',
  },
};

/** The question before it goes on. */
export function webSwitchQuestion(auth) {
  return {
    title: 'Allow upgrades from this page?',
    message: 'Anybody who can use this page can then install the newest official version of Cybertron. Cybertron first checks that the new version really comes from its makers. During an upgrade Cybertron restarts and programs pause for a few minutes. Nothing is installed now.',
    detail: auth === 'none'
      ? 'This grid has no login, so everybody who can open this page could then start an upgrade, but only to the newest signed release.'
      : null,
    confirmLabel: 'Allow upgrades',
    careful: true,
  };
}

/** Why there is no Upgrade button, and no switch for it either: {title, text}, or null. */
export function policyHelp(policy) {
  if (!policy || policy.allowed || policy.can_switch) return null;
  return {
    title: policy.locked ? 'Upgrades from this page are locked' : 'Upgrades from this page are not possible here',
    text: policy.reason,
  };
}

/** A message can name a command in the middle of a sentence. On a Mac or PC: how to get to where it runs, or null. */
export function shellHint(text, platform) {
  const host = FROM_HOST[platform] || FROM_HOST.linux;
  if (!host.shell || !/\b(sudo|journalctl|gridctl|provision\.sh)\b/.test(text)) return null;
  return { text: `The commands in this message are for the grid machine. To open a shell there, run this ${host.where}:`, command: host.shell };
}

/** The launcher on the Mac or PC is not touched by an upgrade from the web: {text, command}, or null. */
export function launcherText(note) {
  if (!note) return null;
  const computer = note.kind === 'mac' ? 'Mac' : 'PC';
  const what = note.version
    ? `The Cybertron launcher on your ${computer} is version ${note.version}, and the newest release needs ${note.wanted} or newer.`
    : `It is not known which version of the Cybertron launcher your ${computer} has.`;
  const where = note.kind === 'mac' ? 'in Terminal' : 'in Windows PowerShell';
  return {
    text: `${what} An upgrade from the web does not change it. To renew it, run this ${where}, in an up-to-date Cybertron folder. It also installs the version in that folder on the grid:`,
    command: note.command,
  };
}

/** What a wait says when no program is working any more. */
export function waitText(status) {
  if (status.preparing === 'tidying') return 'Cybertron is still tidying its data file. Then the upgrade starts.';
  if (status.preparing === 'space') {
    return 'Cybertron is giving back empty space first, so the backup is smaller. This takes up to 3 minutes. Then the upgrade starts.';
  }
  return status.starts_in ? 'No program is working, so it starts within a minute.' : 'It starts now.';
}

/** About the empty space in the backup, for the question before an upgrade; '' when there is nothing to say. */
export function spaceNote(storage) {
  if (!storage) return '';
  if (storage.first) return 'First Cybertron gives back empty space, so the backup is smaller (up to 3 minutes).';
  return storage.empty_bytes ? `About ${size(storage.empty_bytes)} of the backup will be empty space. You can give it back first in Settings > Storage.` : '';
}

const DOING = {
  working: 'working',
  waiting_user: 'waiting for your answer',
  waiting_approval: 'waiting for your approval',
  paused: 'paused in the middle of its work',
};

/** 'waiting for your answer, 2 messages queued' */
export function doing(program) {
  const text = DOING[program.status] || 'working';
  return program.queued ? `${text}, ${plural(program.queued, 'message')} queued` : text;
}

/** Programs that will not get done by themselves: an upgrade would wait for them until its deadline. */
export const needYou = (running) => running.filter((p) => ['waiting_user', 'waiting_approval', 'paused'].includes(p.status));

/** The sentence below the choice what happens to the programs that are working. */
export function runningHelp(choice, running) {
  const queued = running.some((p) => p.queued);
  const later = ' Queued messages are in the conversation after the restart, but do not start by themselves.';
  if (choice === 'stop') return `Their work ends now, as with Stop.${queued ? later : ''}`;
  const stuck = needYou(running).map((p) => p.name);
  return `The upgrade starts when they have finished, and is cancelled if that takes longer than 2 hours. Until then no new work starts.${
    stuck.length ? ` ${stuck.join(', ')} ${stuck.length === 1 ? 'needs' : 'need'} you first.` : ''}${queued ? later : ''}`;
}
