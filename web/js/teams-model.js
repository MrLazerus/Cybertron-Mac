// Program teams without any DOM code, so that Node can test it (tests/test_web_teams.py): routes, the tree of
// units, and every sentence that is built from what the server says. SPEC 4.3 has the shapes.

// --- routes -------------------------------------------------------------------------------

export const TEAM_PAGES = [
  { id: 'org', label: 'Organisation' },
  { id: 'links', label: 'Who can talk' },
  { id: 'messages', label: 'Messages' },
  { id: 'needs', label: 'Needs you' },
];

/** The parts of "#/teams/<page>/<chain>" after "teams" → {page, chainId}. */
export function parseTeamsRoute(parts) {
  const page = TEAM_PAGES.some((p) => p.id === parts[0]) ? parts[0] : 'org';
  const chainId = page === 'messages' && /^[1-9]\d{0,14}$/.test(parts[1] || '') ? Number(parts[1]) : null;
  return { page, chainId };
}

export function teamsHash({ page = 'org', chainId = null } = {}) {
  if (page === 'messages' && chainId != null) return `#/teams/messages/${chainId}`;
  return page === 'org' ? '#/teams' : `#/teams/${page}`;
}

// --- words --------------------------------------------------------------------------------

/** ['a', 'b', 'c'] → "a, b and c". */
export function listWords(words, last = 'and') {
  const all = words.filter(Boolean);
  return all.length < 2 ? all.join('') : `${all.slice(0, -1).join(', ')} ${last} ${all[all.length - 1]}`;
}

export const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

const KINDS = ['note', 'question', 'task', 'reply'];
const KIND_LABELS = { note: 'Note', question: 'Question', task: 'Task', reply: 'Reply', outcome: 'Outcome' };
const KIND_PLURALS = { note: 'notes', question: 'questions', task: 'tasks', reply: 'replies' };
export const SENDABLE = ['note', 'question', 'task'];
export const kindLabel = (kind) => KIND_LABELS[kind] || String(kind || 'Message');

/** ['task', 'note'] → "notes and tasks". Replies belong to questions and tasks, so they are only named when alone. */
export function kindWords(kinds, last = 'and') {
  const known = KINDS.filter((k) => kinds.includes(k));
  const named = known.length > 1 ? known.filter((k) => k !== 'reply') : known;
  return listWords([...named.map((k) => KIND_PLURALS[k]), ...kinds.filter((k) => !KINDS.includes(k))], last);
}

const sameKinds = (a, b) => a.length === b.length && a.every((k) => b.includes(k));

/** Links as sentences, both directions of a pair in one where they are the same. nameOf(program id). */
export function linkSentences(links, nameOf) {
  const out = [];
  const done = new Set();
  const at = new Map((links || []).map((l) => [`${l.from}>${l.to}`, l]));
  for (const [key, link] of at) {
    if (done.has(key)) continue;
    const back = at.get(`${link.to}>${link.from}`);
    if (back && sameKinds(link.kinds, back.kinds)) {
      done.add(`${link.to}>${link.from}`);
      out.push(`${nameOf(link.from)} and ${nameOf(link.to)}: ${kindWords(link.kinds)}, both ways`);
    } else {
      out.push(`${nameOf(link.from)} to ${nameOf(link.to)}: ${kindWords(link.kinds)}`);
    }
  }
  return out;
}

/** A rule as a sentence. nameOf({kind, id}) names a program or a unit. */
export function ruleSentence(rule, nameOf) {
  const from = nameOf(rule.from);
  const to = nameOf(rule.to);
  if (!rule.readable) return `A rule from ${from} to ${to} that cannot be read`;
  const within = rule.from.kind === rule.to.kind && rule.from.id === rule.to.id;
  const what = rule.all_kinds ? '' : kindWords(rule.kinds, rule.effect === 'deny' ? 'or' : 'and');
  const who = within ? `Programs in ${from}` : from;
  const target = within ? 'each other' : to;
  if (rule.effect === 'deny') return `${who} may not send ${what || 'anything'} to ${target}`;
  return `${who} may send ${what || 'everything'} to ${target}`;
}

export const TEMPLATES = [
  { id: 'managers_peers', label: 'Manager and colleagues', text: 'The manager sends the members notes, questions and tasks. The members send the manager, and each other, notes and questions.' },
  { id: 'managers', label: 'Manager only', text: 'The manager sends the members notes, questions and tasks, and they send the manager notes and questions. Members do not write to each other.' },
  { id: 'none', label: 'Nobody', text: 'Being in this unit opens nothing. Only the rules under "Who can talk" count.' },
];
export const templateOf = (id) => TEMPLATES.find((t) => t.id === id) || { id, label: String(id || 'Unknown'), text: '' };

const DIFFERS = {
  internet: 'Internet access', sudo: 'Administrator rights (sudo)', local_network: 'Local network', mcp: 'MCP servers',
  approval: 'Asks before acting', provider: 'Model provider', tools: 'Tools', credentials: 'Passwords and keys',
};
const APPROVAL = { auto: 'acts without asking', ask: 'asks first', readonly: 'read only' };

function valueText(what, value) {
  if (value === true) return 'yes';
  if (value === false) return 'no';
  if (value == null || value === '') return 'not known';
  if (Array.isArray(value)) return value.length ? value.map((v) => valueText('', v)).join(', ') : 'none';
  if (typeof value === 'object') {
    if ('address' in value) return String(value.address || value.protocol || 'not known');
    const name = String(value.name ?? value.resource_id ?? JSON.stringify(value));
    return Array.isArray(value.variables) && value.variables.length ? `${name} (${value.variables.join(', ')})` : name;
  }
  return what === 'approval' ? APPROVAL[value] || String(value) : String(value);
}

/** What differs between the two programs of an open confirmation: [{label, values: [text, text]}]. */
export const differenceRows = (item) => (item.differs || []).map((d) => ({
  label: DIFFERS[d.what] || d.what, values: [0, 1].map((i) => valueText(d.what, (d.values || [])[i])),
}));

/** Why a pass is needed, in one sentence without a full stop. */
export function passSentence(item) {
  const [one, two] = item.names;
  const why = item.reason === 'denied' ? 'who may not write to each other' : 'whose different access you have not confirmed';
  return `${item.carrier_name} passes text between ${one} and ${two}, ${why}`;
}

/** What a change would do, as titled lists of sentences; empty lists are left out. Passes are shown separately. */
export function previewSections(result, nameOf) {
  const links = result.links || { gained: [], lost: [] };
  const requests = (items) => (items || []).map((r) => `${kindLabel(r.kind)} ${r.id} from ${r.from_name} to ${r.to_name}`);
  return [
    { id: 'gained', title: 'New links', lines: linkSentences(links.gained, nameOf) },
    { id: 'lost', title: 'Links that end', lines: linkSentences(links.lost, nameOf) },
    { id: 'waiting', title: 'Wait for your confirmation', lines: (result.waiting || []).map((w) => `${w.names[0]} and ${w.names[1]}: their access differs`) },
    { id: 'ending', title: 'Open requests that end', lines: requests(result.requests_ending) },
    { id: 'blocked', title: 'Messages that are not delivered', lines: requests(result.messages_blocked) },
    { id: 'pausing', title: 'Programs that are paused', lines: (result.pausing || []).map(nameOf) },
    { id: 'resuming', title: 'Programs that go on', lines: (result.resuming || []).map(nameOf) },
  ].filter((s) => s.lines.length);
}

/** The key of a pass, so that a tick survives a new preview; and what the server wants to know about it. */
export const passKey = (p) => `${p.program_ids.join('-')}-${p.carrier_id}`;
export const passOf = (p) => ({ program_ids: p.program_ids, carrier_id: p.carrier_id, fingerprint: p.fingerprint });

// --- chat and approvals -------------------------------------------------------------------

const namesIn = (messages) => listWords([...new Set((messages || []).map((m) => m.name || 'a deleted program'))]);

/** Whose messages are behind an approval or a question; '' in the user's own run when nothing was read. */
export function originLine(origin) {
  if (!origin) return '';
  const all = origin.messages || [];
  const who = namesIn(all);
  if (origin.started_by === 'answer') return 'Started by your answer to an escalation';
  if (origin.started_by === 'outcome') {
    const from = namesIn(all.filter((m) => m.kind === 'outcome'));
    return `Started because a request${from ? ` to ${from}` : ''} ended without a reply, not by you`;
  }
  if (origin.started_by === 'message') {
    if (!who) return 'Started by a message from another program, not by you';
    return `Started by ${all.length === 1 ? `a ${kindLabel(all[0].kind).toLowerCase()}` : 'messages'} from ${who}, not by you`;
  }
  return who ? `Has read messages from ${who}` : '';
}

/** "Always allow" is not offered where the server would refuse it. */
export const alwaysOffered = (origin) => !origin || origin.always !== false;

/** The line above the text box during a wake run; '' otherwise. */
export function wakeLine(teamRun) {
  if (!teamRun) return '';
  const from = teamRun.from || [];
  const who = namesIn(from);
  let what = 'messages from other programs';
  if (teamRun.started_by === 'answer') what = 'your answer to an escalation';
  else if (teamRun.started_by === 'outcome') what = 'a request that ended without a reply';
  else if (from.length === 1) what = `a ${kindLabel(from[0].kind).toLowerCase()} from ${who}`;
  else if (who) what = `messages from ${who}`;
  return `Working on ${what}. Your message joins this run, and its restrictions stay.`;
}

const HOLDS = {
  stopped: 'You stopped this program, so it gets no messages until you release them.',
  restart: 'The server was restarted during a run, so this program gets no messages until you release them.',
  failing: 'Several runs in a row failed, so this program gets no messages until you release them.',
};
export const holdText = (reason) => HOLDS[reason] || 'This program gets no messages until you release them.';

/** The banner of a program that a paused unit covers; '' when none does. */
export function unitPauseText(program) {
  const units = (program && program.paused_by) || [];
  if (!units.length) return '';
  const one = units.length === 1;
  const own = program.own_paused ? ' The program itself is paused, too, and stays paused afterwards.' : '';
  return `Paused with the unit${one ? '' : 's'} ${listWords(units)}. Resume ${one ? 'it' : 'them'} on the Teams page.${own}`;
}

// --- the tree of units --------------------------------------------------------------------

/** Units as a forest in the user's order: [{unit, children, level}]. A unit whose parent is missing is at the top. */
export function unitTree(units) {
  const ids = new Set(units.map((u) => u.id));
  const sorted = [...units].sort((a, b) => (a.position - b.position) || (a.id - b.id));
  const seen = new Set();
  const below = (parentId, level) => sorted
    .filter((u) => (ids.has(u.parent_id) ? u.parent_id : null) === parentId && !seen.has(u.id))
    .map((unit) => {
      seen.add(unit.id);
      return { unit, level, children: below(unit.id, level + 1) };
    });
  return below(null, 1);
}

/** Every node of a tree, in the order in which it is shown. */
export function flatTree(tree) {
  return tree.flatMap((node) => [node, ...flatTree(node.children)]);
}

/** The ids of a unit and of everything below it: where it cannot be moved to. */
export function unitAndBelow(units, id) {
  const node = flatTree(unitTree(units)).find((n) => n.unit.id === id);
  return new Set(node ? flatTree([node]).map((n) => n.unit.id) : [id]);
}

/** "Company / Sales / EMEA" */
export function unitPath(units, id) {
  const byId = new Map(units.map((u) => [u.id, u]));
  const path = [];
  for (let unit = byId.get(id); unit && !path.includes(unit); unit = byId.get(unit.parent_id)) path.unshift(unit);
  return path.map((u) => u.name).join(' / ');
}

/** What gets the focus once key is gone from keys: the next one, else the one before, else null. */
export function neighbour(keys, key) {
  const at = keys.indexOf(key);
  if (at < 0) return keys[0] ?? null;
  return keys[at + 1] ?? keys[at - 1] ?? null;
}

// --- loading ------------------------------------------------------------------------------

/**
 * Calls load() one at a time. Whoever asks while one is under way gets the result of a later one, because what
 * they want to see may have happened after the first was answered. onData(data) gets every result in order.
 */
export function createLoader(load, onData) {
  let running = null;
  let next = null;
  async function once() {
    const data = await load();
    onData(data);
    return data;
  }
  function start() {
    const mine = once();
    running = mine;
    const done = () => {
      if (running === mine) running = null;
    };
    mine.then(done, done);
    return mine;
  }
  return function reload() {
    if (!running) return start();
    if (!next) {
      const again = () => {
        next = null;
        return start();
      };
      next = running.then(again, again);
    }
    return next;
  };
}

// --- Organisation -------------------------------------------------------------------------

/** Every limit in words: {label, hint}. The numbers, with lowest and highest, come from the server. */
export const LIMIT_LABELS = {
  runs_per_hour: { label: 'Runs per hour', hint: 'How many runs messages may start in an hour, for all programs together.' },
  runs_per_day: { label: 'Runs per day', hint: 'How many runs messages may start in 24 hours, for all programs together.' },
  model_calls_per_day: { label: 'Model calls per day', hint: 'How often these runs may ask their models in 24 hours. This is what costs money.' },
  share_percent: { label: 'Share of one program (%)', hint: 'How much of the three limits above the chains of one program may use up.' },
  parallel_runs: { label: 'Runs at the same time', hint: 'How many runs that messages have started may work at once.' },
  model_calls_per_run: { label: 'Model calls per run', hint: 'After this many model calls a run that a message started has to finish.' },
  work_minutes_per_run: { label: 'Minutes per run', hint: 'After this much working time a run that a message started is stopped.' },
  hops: { label: 'Steps in a chain', hint: 'How often requests may be passed on, one leading to the next.' },
  chain_messages: { label: 'Messages in a chain', hint: 'How many messages one chain may have.' },
  chain_messages_per_program: { label: 'Messages of one program in a chain', hint: 'How many of them one program may send.' },
  messages_per_hour_per_link: { label: 'Messages per hour to one program', hint: 'How many messages a program may send the same receiver in an hour.' },
  messages_per_hour_per_program: { label: 'Messages per hour of one program', hint: 'How many messages a program may send in an hour, to everybody together.' },
  waiting_requests: { label: 'Waiting requests', hint: 'How many questions and tasks may wait for one program.' },
  waiting_requests_per_sender: { label: 'Waiting requests from one sender', hint: 'How many of them may come from the same program.' },
  unread_notes_per_sender: { label: 'Unread notes from one sender', hint: 'How many unread notes a program may have from the same sender.' },
  escalations_per_hour: { label: 'Items for you per hour', hint: 'How many items a program may put on your list in an hour.' },
  user_wait_hours: { label: 'Hours to wait for you', hint: 'How long such a run waits when it needs your answer or approval.' },
  open_hours: { label: 'Hours until an unread message expires', hint: 'A message that nobody opens in this time expires.' },
  finish_days: { label: 'Days to finish', hint: 'A request that is not finished, or an item on your list that is not answered, ends after this many days.' },
  subject_chars: { label: 'Length of a subject', hint: 'In characters.' },
  text_chars: { label: 'Length of a text', hint: 'In characters.' },
};

export const LIMIT_GROUPS = [
  { label: 'Model budget', names: ['runs_per_hour', 'runs_per_day', 'model_calls_per_day', 'share_percent'] },
  { label: 'Each run', names: ['parallel_runs', 'model_calls_per_run', 'work_minutes_per_run'] },
  { label: 'Each chain', names: ['hops', 'chain_messages', 'chain_messages_per_program'] },
  { label: 'Each program', names: ['messages_per_hour_per_link', 'messages_per_hour_per_program', 'waiting_requests', 'waiting_requests_per_sender', 'unread_notes_per_sender', 'escalations_per_hour'] },
  { label: 'Time', names: ['user_wait_hours', 'open_hours', 'finish_days'] },
  { label: 'Length', names: ['subject_chars', 'text_chars'] },
];

/** What was typed for a limit as a number, or null when it is no whole number between min and max. */
export function readLimit(text, { min, max }) {
  const value = /^\s*\d{1,9}\s*$/.test(text) ? Number(text) : NaN;
  return value >= min && value <= max ? value : null;
}

/** Meters for the Organisation page: [{id, label, hint, percent, text}]. */
export function usageRows(data) {
  const row = (id, label, hint, used, max) => ({
    id, label, hint, percent: max > 0 ? Math.min(100, Math.round((used / max) * 100)) : 0, text: `${used} of ${max}`,
  });
  const out = [];
  if (data.activity) {
    for (const [name, used] of [['runs_per_hour', 'runs_last_hour'], ['runs_per_day', 'runs_last_day'], ['model_calls_per_day', 'model_calls_last_day']]) {
      out.push(row(name, LIMIT_LABELS[name].label, LIMIT_LABELS[name].hint, data.activity[used], data.limits[name].value));
    }
  }
  out.push(row('units', 'Units', `There can be at most ${data.usage.max_units} units, ${data.usage.max_levels} levels deep.`, data.usage.units, data.usage.max_units));
  out.push(row('rules', 'Rules', 'Cut links do not count, so you can always cut one.', data.usage.rules, data.usage.max_rules));
  return out;
}

// --- Who can talk -------------------------------------------------------------------------

/** Links by pair, in the order of the server: [{key, ids: [a, b], lines: [sentence]}]. */
export function linkPairs(links, nameOf) {
  const pairs = new Map();
  for (const link of links || []) {
    const ids = link.from < link.to ? [link.from, link.to] : [link.to, link.from];
    const key = ids.join('-');
    if (!pairs.has(key)) pairs.set(key, { key, ids, links: [] });
    pairs.get(key).links.push(link);
  }
  return [...pairs.values()].map(({ key, ids, links: own }) => ({ key, ids, lines: linkSentences(own, nameOf) }));
}

/** "program:3" ↔ {kind: 'program', id: 3}, for lists with units and programs. */
export const sideValue = (side) => (side ? `${side.kind}:${side.id}` : '');
export function sideOf(value) {
  const match = /^(unit|program):(\d+)$/.exec(value || '');
  return match ? { kind: match[1], id: Number(match[2]) } : null;
}

// --- Messages -----------------------------------------------------------------------------

const MESSAGE_STATES = {
  waiting: 'Waiting', opened: 'Read', answered: 'Answered', done: 'Done', failed: 'Failed', declined: 'Declined', unanswered: 'No answer',
  undelivered: 'Not read', expired: 'Expired', cancelled: 'Called off', stopped: 'Stopped', blocked: 'Not delivered',
};
export const MESSAGE_STATE_NAMES = Object.keys(MESSAGE_STATES);

/** The state of a message in words. What is being read and what is being worked on is the same state. */
export function messageState(state, kind = '') {
  if (state === 'opened' && (kind === 'question' || kind === 'task')) return 'In progress';
  return MESSAGE_STATES[state] || String(state || 'Unknown');
}

/** ok | wait | bad: the colour of a state. */
export function stateTone(state) {
  if (['opened', 'answered', 'done', 'delivered'].includes(state)) return 'ok';
  return ['waiting', 'open', 'interrupted'].includes(state) ? 'wait' : 'bad';
}

const REASONS = {
  policy: 'the rules no longer allow it', user: 'you stopped the chain', kill: 'the kill switch was on', stopped: 'you stopped the program',
  reset: 'the program was reset', deleted: 'the program was deleted', sender: 'the sender called it off', chain: 'its chain was stopped',
  request: 'the request it belongs to expired', closed: 'you closed it', expired: 'there was no answer in time',
};
/** Why something ended, for after a colon; '' when there is nothing to add. */
export const reasonText = (reason) => (reason ? REASONS[reason] || String(reason) : '');

const STARTERS = {
  user: 'you', routine: 'a routine', message: 'a message', outcome: 'a request that ended without a reply', answer: 'your answer',
};
export const starterText = (startedBy) => STARTERS[startedBy] || 'an earlier run';

const CHAIN_STATES = { open: 'In progress', done: 'Finished', closed: 'Stopped' };
export const chainState = (state) => CHAIN_STATES[state] || String(state || 'Unknown');

const RUN_OUTCOMES = { done: 'Finished', error: 'Ended in an error', stopped: 'Stopped', cancelled: 'Called off', interrupted: 'Interrupted' };
export const runOutcome = (run) => (run.outcome ? RUN_OUTCOMES[run.outcome] || run.outcome : run.started_at ? 'Running' : 'About to start');

/** "Stop chain" does something while one of its messages waits or one of its runs goes on, as in the server. */
export const chainCanStop = (chain) => chain.state === 'open' || chain.messages.some((m) => m.state === 'waiting')
  || chain.runs.some((r) => r.kind === 'wake' && !r.outcome);

/** Everything in a chain in the order in which it happened: [{key, type: message|run|escalation, at, item}]. */
export function chainSteps(chain) {
  // At the same time: a program's own run comes before what it sent, every other run after what started it.
  const order = { message: 1, run: 2, escalation: 3 };
  const rank = (s) => (s.type === 'run' && s.item.kind === 'own' ? 0 : order[s.type]);
  const step = (type, item, at) => ({ key: `${type}-${item.id}`, type, at: at || '', item });
  return [
    ...chain.messages.map((m) => step('message', m, m.created_at)),
    ...chain.runs.map((r) => step('run', r, r.started_at || r.created_at)),
    ...chain.escalations.map((e) => step('escalation', e, e.created_at)),
  ].sort((a, b) => (a.at < b.at ? -1 : a.at > b.at ? 1 : rank(a) - rank(b) || a.item.id - b.item.id));
}

/** "2 min 5 s" between two times in milliseconds; '' when one is missing. */
export function duration(from, to) {
  if (!Number.isFinite(from) || !Number.isFinite(to) || to < from) return '';
  const secs = Math.round((to - from) / 1000);
  if (secs < 60) return `${secs} s`;
  const mins = Math.floor(secs / 60);
  return mins < 60 ? `${mins} min ${secs % 60} s` : `${Math.floor(mins / 60)} h ${mins % 60} min`;
}

// --- Needs you ----------------------------------------------------------------------------

/** What waits for the user, as needs_you of the server counts it, and what is only shown with it. */
export function needsParts(data) {
  const open = (data.confirmations && data.confirmations.open) || [];
  return {
    open: data.escalations.filter((e) => e.state === 'open'),
    answered: data.escalations.filter((e) => e.state !== 'open'),
    held: data.held,
    closed: open.filter((c) => c.type !== 'pass' && c.lapsed),
    passes: open.filter((c) => c.type === 'pass' && c.blocks),
    waiting: open.filter((c) => (c.type === 'pass' ? !c.blocks : !c.lapsed)),
    reached: data.activity ? data.activity.reached : [],
    badRules: data.rules.filter((r) => !r.readable),
    unclear: data.unclear || [],
  };
}

/** Whose text may be in an item on the user's list; '' when it is only the program's own. */
export function itemSources(item) {
  const who = listWords(item.origins.map((o) => o.name));
  if (!who) return '';
  const more = item.other_exposure ? ` ${item.program_name} has also read messages from ${plural(item.other_exposure, 'other program')} before.` : '';
  return `Written after reading messages from ${who}, so it may repeat what they say.${more}`;
}
