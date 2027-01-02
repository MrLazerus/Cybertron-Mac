// The Code tab without its elements: models and their context, diffs, paths, and the messages of a
// session kept current by events. Nothing here touches the document (tests/test_web_code.py).

import { stitch } from './messages.js';

export const MIN_CONTEXT = 64000;

export const num = (n) => Number(n || 0).toLocaleString('en-US');

/** 1234 → "1.2k": for counters that only need to give an idea. */
export function shortCount(n) {
  const value = Number(n || 0);
  if (value < 1000) return String(value);
  if (value < 1e6) return `${value < 10000 ? (value / 1000).toFixed(1) : Math.round(value / 1000)}k`;
  return `${(value / 1e6).toFixed(1)}M`;
}

// --- models -------------------------------------------------------------------------------

export const modelKey = (option) => (option ? `${option.provider_id}:${option.model}` : '');

export function contextText(option) {
  return option.context_tokens ? `reads ${num(option.context_tokens)} tokens at once` : 'context size unknown';
}

/**
 * What to say about a model before it is used: {state: 'ok' | 'small' | 'unknown' | 'none', title, text}.
 * 'small' cannot be used; 'unknown' is for the user to decide.
 */
export function judgeModel(option, min = MIN_CONTEXT) {
  if (!option) {
    return { state: 'none', title: 'No model is set up yet', text: 'Add one in Settings, LLM providers. Then come back here.' };
  }
  if (!option.context_tokens) {
    return {
      state: 'unknown',
      title: 'Is this model big enough?',
      text: `Cybertron does not know how much ${option.model} can read at once.${option.assumed ? ' Its settings still have the standard value, which may not be right.' : ''} `
        + `Coding needs at least ${num(min)} tokens: with less, the agent forgets the code it has just read and makes mistakes. `
        + 'Look it up in the description of the model. If it is the model of a provider, you can enter its real number in Settings, LLM providers.',
    };
  }
  if (option.context_tokens < min) {
    return {
      state: 'small',
      title: 'This model is too small for coding',
      text: `${option.model} can read ${num(option.context_tokens)} tokens at once, and coding needs at least ${num(min)}. With less, the agent `
        + 'forgets the code it has just read. Please pick another model.',
    };
  }
  return { state: 'ok', title: '', text: '' };
}

/** The models in the order they are offered: big enough, unknown, too small. */
export function groupModels(models, min = MIN_CONTEXT) {
  const groups = { ok: [], unknown: [], small: [] };
  for (const option of models || []) groups[judgeModel(option, min).state].push(option);
  return groups;
}

// --- paths and files ------------------------------------------------------------------------

export function joinPath(dir, name) {
  return !dir || dir === '.' ? name : `${dir}/${name}`;
}

export const baseName = (path) => String(path || '').split('/').pop() || '~';

/** A path below the home folder, shown from the project folder when it is in there. */
export function shownPath(path, folder) {
  if (folder && folder !== '.' && path.startsWith(`${folder}/`)) return path.slice(folder.length + 1);
  return folder && folder !== '.' ? `~/${path}` : path;
}

export const folderName = (folder) => (folder && folder !== '.' ? `~/${folder}` : '~ (the whole home folder)');

export function sortEntries(entries) {
  return (entries || []).slice().sort((a, b) => (
    (a.type === 'dir') === (b.type === 'dir') ? a.name.localeCompare(b.name) : a.type === 'dir' ? -1 : 1));
}

/** All folders above a file: 'a/b/c.txt' → ['a', 'a/b']. */
export function parents(path) {
  const parts = String(path).split('/').slice(0, -1);
  return parts.map((_, i) => parts.slice(0, i + 1).join('/'));
}

export const CHANGE_LABEL = { added: 'New', changed: 'Changed', deleted: 'Deleted' };

// --- diffs --------------------------------------------------------------------------------

/** The hunks of a diff as rows: {kind: 'gap' | 'same' | 'add' | 'del', old, now, text}. */
export function diffRows(diff) {
  const rows = [];
  for (const hunk of diff?.hunks || []) {
    let { old, new: now } = hunk;
    if (rows.length || old > 1 || now > 1) rows.push({ kind: 'gap', old: null, now: null, text: `line ${now}` });
    for (const [sign, text] of hunk.lines) {
      if (sign === '-') {
        rows.push({ kind: 'del', old, now: null, text });
        old += 1;
      } else if (sign === '+') {
        rows.push({ kind: 'add', old: null, now, text });
        now += 1;
      } else {
        rows.push({ kind: 'same', old, now, text });
        old += 1;
        now += 1;
      }
    }
  }
  return rows;
}

export const diffTotals = (diff) => (diff ? `+${diff.added} −${diff.removed}` : '');

// --- messages -----------------------------------------------------------------------------

/**
 * The messages of one session. page() takes what the server sends, message() and delta() the events.
 * delta() returns false when text is missing in between: the caller then loads the session again.
 */
export function createThread() {
  let list = [];
  let byId = new Map();
  let early = null; // events that came while a page was on its way
  let more = false;

  function put(message) {
    const at = list.findIndex((m) => m.id >= message.id);
    if (at === -1) list.push(message);
    else if (list[at].id === message.id) list[at] = message;
    else list.splice(at, 0, message);
    byId.set(message.id, message);
  }

  const thread = {
    get list() { return list; },
    get more() { return more; },
    get: (id) => byId.get(id) || null,
    /** Before the newest page is asked for. */
    expect() {
      early = [];
    },
    /** The newest page. Older messages that are here already stay, if they join up with it. */
    page(messages, hasMore) {
      const first = messages.length ? messages[0].id : Infinity;
      const joined = list.some((m) => m.id >= first);
      const older = joined ? list.filter((m) => m.id < first) : [];
      if (!older.length) more = Boolean(hasMore);
      list = [];
      byId = new Map();
      for (const m of older.concat(messages)) put(m);
      const events = early || [];
      early = null;
      for (const [what, data] of events) thread[what](data);
    },
    /** A page before the oldest one. Returns the messages that are new. */
    before(messages, hasMore) {
      const fresh = messages.filter((m) => !byId.has(m.id));
      for (const m of fresh) put(m);
      more = Boolean(hasMore);
      return fresh;
    },
    fail() {
      early = null;
    },
    message(message) {
      if (early) early.push(['message', message]);
      const known = byId.get(message.id);
      // While it grows, what the pieces have given us is ahead of what an event repeats.
      if (known && known.streaming && message.streaming && known.content.length > message.content.length) return;
      put(message);
    },
    delta(data) {
      if (early) {
        early.push(['delta', data]);
        return true;
      }
      const message = byId.get(data.message_id);
      if (!message) return false;
      const field = data.field === 'reasoning' ? 'reasoning' : 'content';
      const text = stitch(message[field], data.offset, data.text);
      if (text == null) return false;
      message[field] = text;
      message.streaming = true;
      return true;
    },
  };
  return thread;
}

// --- sessions and cards -------------------------------------------------------------------

export const sessionTitle = (session) => session.title || 'New session';

export const isActive = (session) => Boolean(session) && !['idle', 'error'].includes(session.status);

/** The line above the message box: {cls, text, run}, or null when there is nothing to say. */
export function statusLine(session) {
  switch (session?.status) {
    case 'working':
      return { cls: 'sl-working', text: !session.status_detail || session.status_detail === 'thinking' ? 'Thinking…' : `Working: ${session.status_detail}`, run: true };
    case 'waiting_approval':
      return { cls: 'sl-waiting', text: 'Waiting for your decision on the card above', run: false };
    case 'paused':
      return { cls: 'sl-muted', text: 'The program is paused. The session goes on when you resume it.', run: false };
    default:
      return null;
  }
}

/** Who asks, for an approval card: "Session title · model (provider)". */
export function askerText(code) {
  if (!code) return '';
  const model = code.model ? `${code.model}${code.provider ? ` (${code.provider})` : ''}` : '';
  return [code.title ? `“${code.title}”` : '', model].filter(Boolean).join(' · ');
}

// --- rules ----------------------------------------------------------------------------------

export const RULE_ACTIONS = [['shell', 'Run a command'], ['edit', 'Change a file'], ['read', 'Read a file'], ['*', 'Anything']];
export const RULE_EFFECTS = [['allow', 'Allow'], ['ask', 'Ask me'], ['deny', 'Never']];

/** Problem with a list of rules, or ''. */
export function rulesProblem(rules) {
  const at = rules.findIndex((rule) => !rule.pattern.trim());
  return at === -1 ? '' : `Rule ${at + 1} is empty. Write what it is about, or * for everything.`;
}
