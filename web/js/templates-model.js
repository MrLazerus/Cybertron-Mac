// Ready-made teams without any DOM code, so that Node can test it (tests/test_web_templates.py): search, the
// words for what the server says, and what the forms send. The shapes are those of /api/templates.

import { flatTree, plural, unitPath, unitTree } from './teams-model.js';

export const MAX_TEXT = 40000; // characters of one instruction text, as in the server

export const VARIANTS = [['small', 'Small'], ['large', 'Large']];
export const VARIANT_INFO = {
  name: 'Small and Large',
  does: 'Large has more programs, each with one narrow job and detailed instructions. Small has the few most important roles with short instructions.',
  changes: 'How many programs are made, and which instructions they get. Large needs models that can read a lot at once. Small also works with smaller models, such as local ones.',
  undo: 'You can switch back at any time before the team is created. A team that exists keeps its version.',
};
export const INTERNET_INFO = {
  name: 'Internet access',
  does: 'Lets the programs of this team open web pages and reach services on the internet.',
  changes: 'While it is off, the programs work only with what you give them. While it is on, everything that can leave Cybertron still asks you with a card first.',
  undo: 'Switch it off here, or later for each program under Resources.',
};
export const optionalInfo = (role) => ({
  name: `${role.title} (optional)`,
  does: role.summary || 'Adds this program to the team.',
  changes: 'The team gets one more program, which uses one more place in the grid.',
  undo: 'Untick it before you create the team, or delete the program later.',
});

// --- teams and roles ----------------------------------------------------------------------

const TEAM_ICONS = {
  'software-engineering': 'code', 'data-analytics': 'chart', 'research-insights': 'flask', marketing: 'megaphone',
  'content-studio': 'film', sales: 'target', 'customer-support': 'headset', 'finance-accounting': 'calculator',
  'legal-compliance': 'scales', 'people-hr': 'people', 'operations-projects': 'board', 'procurement-vendors': 'cart',
  'executive-office': 'briefcase', 'platform-devops': 'server', 'microsoft-infrastructure': 'windows',
};
export const TEAM_ICON_NAMES = Object.values(TEAM_ICONS);

/** The icon of a team: its own, where the page has a picture for it. known(name) → boolean. */
export function teamIcon(team, known) {
  return TEAM_ICONS[team.id] || (team.icon && known(team.icon) ? team.icon : 'team');
}

/** The roles of one version; optional ones only when they are chosen. */
export const rolesOf = (team, variant, optional = []) => team.roles
  .filter((r) => r.variants.includes(variant) && (!r.optional || optional.includes(r.id)));
export const optionalRoles = (team, variant) => team.roles.filter((r) => r.optional && r.variants.includes(variant));

export function countText(team, variant) {
  const more = optionalRoles(team, variant).length;
  const n = team.counts && Number.isFinite(team.counts[variant]) ? team.counts[variant] : rolesOf(team, variant).length;
  return `${plural(n, 'program')}${more ? `, ${more} optional` : ''}`;
}

const folded = (text) => String(text || '').toLowerCase();

/**
 * Teams in which every word of the query is found: [{team, role}]. role is the title of a role that has to be
 * named, because the words are not in the name and the description alone; '' otherwise.
 */
export function searchTeams(teams, query) {
  const words = folded(query).split(/\s+/).filter(Boolean);
  if (!words.length) return teams.map((team) => ({ team, role: '' }));
  const has = (text, list = words) => list.every((w) => text.includes(w));
  const out = [];
  for (const team of teams) {
    const own = folded(`${team.name} ${team.description}`);
    const roles = team.roles.map((r) => ({ title: r.title, text: folded(`${r.title} ${r.summary}`) }));
    if (!has([own, ...roles.map((r) => r.text)].join('\n'))) continue;
    const missing = words.filter((w) => !own.includes(w));
    const role = missing.length ? roles.find((r) => has(r.text, missing)) || roles.find((r) => missing.some((w) => r.text.includes(w))) : null;
    out.push({ team, role: role ? role.title : '' });
  }
  return out;
}

/** Groups with their teams, in the order of the server; empty ones are left out. found: as from searchTeams. */
export function groupTeams(groups, found) {
  return groups.map((group) => ({ ...group, items: found.filter((f) => f.team.group === group.id) })).filter((g) => g.items.length);
}

export const foundText = (n) => (n ? `${plural(n, 'team')} found in all groups` : 'No team found');

// --- models -------------------------------------------------------------------------------

const FITS = {
  good: { text: 'Fits', cls: 'is-good' },
  warn: { text: 'Check models', cls: 'is-warn' },
  none: { text: 'No model', cls: 'is-none' },
};
export const fitView = (level) => FITS[level] || { text: 'Not checked', cls: 'is-none' };

/** What goes into "resources". own: Map of role id → {provider_id, model}; only the given roles count. */
export function resourcesBody(standard, own, roleIds) {
  const roles = {};
  for (const id of roleIds) if (own.has(id)) roles[id] = own.get(id);
  return { default: standard, roles };
}

/**
 * The button and the line beside it. fit: the last answer, or null; problem: why there is none.
 * Only a full grid stops the user: a warning about a model never does.
 */
export function createView(fit, problem = '') {
  const places = fit && fit.programs;
  if (places && places.ok === false) {
    return {
      disabled: true, label: 'Create team', tone: 'bad',
      text: `This team needs ${plural(places.needed, 'place')}, but ${places.free ? `only ${places.free}` : 'none'} ${places.free === 1 ? 'is' : 'are'} free in the grid. Delete programs you no longer need, or choose the Small version.`,
    };
  }
  if (!fit) return { disabled: false, label: 'Create team', tone: '', text: problem ? `The models could not be checked: ${problem}` : 'Checking the models…' };
  const good = fit.level === 'good';
  return { disabled: false, label: good ? 'Create team' : 'Create team anyway', tone: good ? 'good' : 'warn', text: fit.summary || fitView(fit.level).text };
}

export const placesText = (programs) => (programs ? `Uses ${programs.needed} of ${plural(programs.free, 'free place')} in the grid.` : '');

// --- where the team goes ------------------------------------------------------------------

/** [[value, text]] for the list "Where to put it". */
export function placeOptions(units, groupLabel) {
  return [
    ['group', `In the unit "${groupLabel}"${units.some((u) => u.parent_id == null && u.name === groupLabel) ? '' : ' (is made)'}`],
    ['', 'At the top, in no other unit'],
    ...flatTree(unitTree(units)).map((n) => [String(n.unit.id), `Below ${unitPath(units, n.unit.id)}`]),
  ];
}
export const placeOf = (value) => (value === 'group' ? 'group' : value ? Number(value) : null);

// --- signature ----------------------------------------------------------------------------

const SIGNATURES = {
  signed: ['is-good', 'These teams are signed and unchanged.'],
  unsigned: ['is-warn', 'This copy is not signed yet. It was only checked for damage.'],
  unverified: ['is-warn', 'The signature could not be checked on this machine.'],
  bad: ['is-bad', 'The signature is not valid.'],
};
export function signatureView(signature) {
  const [cls, text] = SIGNATURES[signature && signature.state] || ['is-warn', 'Nothing is known about the signature.'];
  return { cls, text: (signature && signature.text) || text, fingerprint: (signature && signature.fingerprint) || '' };
}

// --- instruction texts --------------------------------------------------------------------

/** The files of a version as titled lists: roles in the order of the team, then the rules. */
export function fileSections(files, team, variant) {
  const order = new Map(team.roles.map((r, i) => [r.id, i]));
  const role = (id) => team.roles.find((r) => r.id === id) || {};
  const roles = files.filter((f) => f.kind === 'role').sort((a, b) => (order.get(a.role) ?? 99) - (order.get(b.role) ?? 99))
    .map((f) => ({ ...f, title: role(f.role).title || f.title, summary: role(f.role).summary || '', badges: roleBadges(role(f.role), variant) }));
  const rest = (kinds, summary) => files.filter((f) => kinds.includes(f.kind)).map((f) => ({ ...f, summary: summary[f.kind], badges: [] }));
  return [
    { id: 'roles', label: 'Roles', items: roles },
    { id: 'rules', label: 'Rules for everybody', items: rest(['team', 'common'], { team: 'Every program of this team gets these.', common: 'Every ready-made team gets these.' }) },
  ].filter((s) => s.items.length);
}

/** In the Small version of some teams the lead checks the work as well. */
export const roleBadges = (role, variant) => [
  role.lead ? 'Lead' : '', role.checker || (variant === 'small' && role.checks_in_small) ? 'Checker' : '', role.optional ? 'Optional' : '',
].filter(Boolean);

/**
 * One shape for a text of the library and for a file of a program: {content, standard, edited, missing, newer,
 * differs}. standard is null when there is no default to go back to; differs: there is one, and it is another text.
 */
export function textState(data) {
  const missing = data.state === 'missing';
  const edited = data.edited === true || data.state === 'edited';
  const newer = Boolean(data.default_changed);
  const standard = data.default ?? null;
  return {
    content: data.content || '', standard, missing, edited, newer,
    differs: standard !== null && (missing || edited || newer),
  };
}

/** What the user should know about a text before reading it; '' when there is nothing. */
export function textNotice(text) {
  if (text.missing) {
    return text.standard === null ? 'This file is gone from the program, and there is no default to put back. You can write a new one.'
      : 'This file is gone from the program. "Reset to default" puts it back.';
  }
  if (text.newer && text.edited) return 'A newer default is available. Your text stays as it is until you reset it. You can read the new one under "Default".';
  return text.newer ? 'A newer default is available. "Reset to default" takes it over.' : '';
}

/** What is wrong with a text before it is saved; '' when nothing is. */
export function textProblem(text, max = MAX_TEXT) {
  if (!text.trim()) return 'The text is empty. Use "Reset to default" to get the original back.';
  return max && text.length > max ? `The text is too long: ${text.length.toLocaleString('en')} of at most ${max.toLocaleString('en')} characters.` : '';
}

// --- making a team ------------------------------------------------------------------------

export function progressView(team) {
  const total = Math.max(1, team.total || 1);
  const done = Math.min(total, Math.max(0, team.done || 0));
  // "current" is the name of a program, or words of the server for the steps before and after the programs.
  const words = /^(Putting the team together|Removing what was made)$/.test(team.current || '');
  const now = words ? team.current : done >= total ? 'Putting the team together' : team.current ? `Making ${team.current}` : 'Starting';
  return { percent: Math.round((done / total) * 100), text: now, count: `${done} of ${plural(total, 'program')}` };
}

/** The roles of a team that get Heavy coding when it is made. hook: hooks.code_tab of GET /api/templates. */
export function codingRoles(hook, team, roles) {
  const ids = hook?.available && Object.hasOwn(hook.roles || {}, team.id) ? hook.roles[team.id] : [];
  return roles.filter((r) => ids.includes(r.id));
}

/** “A”, “A and B”, “A, B and C”. */
export const nameList = (names) => (names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`);

/** What the page of a new team says about the Code tab; '' for a team without coding roles. nameOf: program id → name. */
export function codingText(team, nameOf) {
  const names = (on) => nameList((team.coding || []).filter((c) => c.on === on).map((c) => nameOf(c.program_id)));
  const [on, off] = [names(true), names(false)];
  return [on && `Heavy coding is on for ${on}. You can give them coding tasks in their Code tab.`, off && `Heavy coding is off for ${off}.`,
    (on || off) && 'You can change this for each program in its Settings tab.'].filter(Boolean).join(' ');
}

/** The lead of a team that was made: the manager of its unit, else the program that says so, else the first. */
export function leadOf(team, units, getProgram) {
  const unit = (units || []).find((u) => u.id === team.unit_id);
  if (unit && team.program_ids.includes(unit.manager_id)) return unit.manager_id;
  return team.program_ids.find((id) => getProgram(id)?.template?.lead) ?? team.program_ids[0] ?? null;
}

/** How many links inside the team wait for the user. data: GET /api/teams. */
export function linksToConfirm(team, data) {
  const ids = new Set(team.program_ids);
  return ((data && data.confirmations && data.confirmations.open) || []).filter((c) => c.program_ids.every((id) => ids.has(id))).length;
}

// --- test drive ---------------------------------------------------------------------------

const STEP_STATES = { waiting: ['Waiting', 'is-wait'], running: ['Working', 'is-run'], done: ['Done', 'is-done'], failed: ['Failed', 'is-failed'] };
export const stepView = (state) => ({ text: (STEP_STATES[state] || STEP_STATES.waiting)[0], cls: (STEP_STATES[state] || STEP_STATES.waiting)[1] });

/** The line above the steps, also read out by a screen reader. */
export function trialLine(trial) {
  if (!trial) return '';
  const steps = trial.steps || [];
  if (trial.state === 'running') {
    const at = steps.findIndex((s) => s.state === 'running');
    return at < 0 ? 'The test drive is starting.' : `Step ${at + 1} of ${steps.length}: ${steps[at].title} is working.`;
  }
  const end = { done: 'The test drive is finished.', stopped: 'The test drive was stopped.', failed: 'The test drive failed.' }[trial.state] || '';
  return trial.detail ? `${end} ${trial.detail}`.trim() : end;
}
