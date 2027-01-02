// Client state: one snapshot from /api/state kept current by SSE events (SPEC §4.4),
// plus a tiny pub/sub so views re-render only on what they care about.
//
// Topics: 'programs' (any change to the list, its order included), 'program' (Program), 'program.deleted' (id), 'providers',
// 'speech' (the grid's speech-to-text choice, state.speech),
// 'teams' (state.teams, or anything GET /api/teams shows), the events 'team.chain' and 'team.message',
// 'template.team' (a ready-made team that is being made), 'template.trial' (its test drive, or null),
// 'teams.unit' (state.showUnit was set),
// 'secrets' (how the stored secrets are kept, state.secrets), 'secrets.stale' (ask again),
// 'approvals', 'kill', 'conn', 'route', 'resync', 'brain' ({program_id}), 'resources' ({program_id};
// null: the shared list), 'gpu' (something about Use GPU has changed; GET /api/gpu says what),
// and the raw message events 'message.created' | 'message.delta' | 'message.updated', and those of the
// Code tab: 'code.session' | 'code.session_deleted' | 'code.message' | 'code.delta' | 'code.changes'
// | 'code.settings'.

import { normalizeSpeech } from './speech-model.js';
import { normalizeSecrets } from './secrets-model.js';

const listeners = new Map();

export const state = {
  ready: false,
  version: '',
  pageVersion: '', // of the server when this page was loaded; an upgrade makes it another one
  hostname: '',
  browser: '',
  auth: '', // 'none' (no login) | 'password'
  bind: '', // address the server listens on
  allowFrom: [], // CYBERTRON_ALLOW_FROM: who may connect besides the grid machine itself
  kill: false,
  conn: 'connecting', // connecting | live | offline
  programs: new Map(), // id → Program
  providers: [],
  speech: normalizeSpeech(null), // {engine, provider_id, model, language}: Settings > Speech to text
  teams: { enabled: false, needs_you: 0 }, // messages between programs; the Teams view loads the rest
  showUnit: null, // a unit that Teams > Organisation brings into view once, as soon as it has it
  secrets: normalizeSecrets(null), // GET /api/secrets: Settings > Stored secrets
  approvals: new Map(), // id → pending Approval
  route: { view: 'program', programId: null, tab: 'chat' },
};

export function on(topic, fn) {
  if (!listeners.has(topic)) listeners.set(topic, new Set());
  listeners.get(topic).add(fn);
  return () => listeners.get(topic)?.delete(fn);
}

export function emit(topic, payload) {
  const set = listeners.get(topic);
  if (!set) return;
  for (const fn of Array.from(set)) {
    try {
      fn(payload);
    } catch (err) {
      console.error(`listener for "${topic}" failed`, err);
    }
  }
}

/** Collects unsubscribe functions so a view can drop all its listeners at once. */
export function scope() {
  const offs = [];
  return {
    on(topic, fn) {
      offs.push(on(topic, fn));
    },
    add(off) {
      offs.push(off);
    },
    dispose() {
      while (offs.length) {
        try {
          offs.pop()();
        } catch (err) {
          console.error('cleanup failed', err);
        }
      }
    },
  };
}

export const getProgram = (id) => state.programs.get(Number(id)) || null;

// An order the user has chosen but the server has not confirmed yet (reorder.js): while it is
// set it wins over the stored positions, so live updates (program.updated, a resync) cannot move a
// row back under the user's hands. null = the server's order.
let orderOverride = null;

/** Set (array of ids) or clear (null) the unconfirmed order; emits 'programs'. */
export function setOrderOverride(order) {
  orderOverride = Array.isArray(order) ? new Map(order.map((id, index) => [Number(id), index])) : null;
  emit('programs');
}

export const hasOrderOverride = () => orderOverride !== null;

/** Store the server's order (ids, first to last) as positions 1..n; emits 'programs' if one moved. */
export function applyOrder(order) {
  if (!Array.isArray(order)) return;
  let moved = false;
  order.forEach((id, index) => {
    const program = state.programs.get(Number(id));
    if (program && program.position !== index + 1) {
      program.position = index + 1;
      moved = true;
    }
  });
  if (moved) emit('programs');
}

const rank = (program) => (Number.isFinite(program.position) ? program.position : Number.MAX_SAFE_INTEGER);

/**
 * Programs in the user's order (Program.position; the id breaks ties and orders a server that sends
 * no position by creation). Stable, so the list never reshuffles by itself under the pointer.
 */
export function programList() {
  const programs = Array.from(state.programs.values());
  if (orderOverride) {
    const at = (program) => (orderOverride.has(program.id) ? orderOverride.get(program.id) : Number.MAX_SAFE_INTEGER);
    return programs.sort((a, b) => at(a) - at(b) || rank(a) - rank(b) || a.id - b.id);
  }
  return programs.sort((a, b) => rank(a) - rank(b) || a.id - b.id);
}

export function pendingApprovals(programId = null) {
  const all = Array.from(state.approvals.values()).sort((a, b) => a.id - b.id);
  return programId == null ? all : all.filter((a) => a.program_id === Number(programId));
}

export function defaultProvider() {
  return state.providers.find((p) => p.is_default) || state.providers[0] || null;
}

export const getProvider = (id) => state.providers.find((p) => p.id === Number(id)) || null;

export function applySnapshot(snap) {
  state.version = snap.version || '';
  state.pageVersion = state.pageVersion || state.version;
  state.hostname = snap.hostname || '';
  state.browser = snap.browser || '';
  state.auth = snap.auth === 'none' || snap.auth === 'password' ? snap.auth : '';
  state.bind = typeof snap.bind === 'string' ? snap.bind : '';
  state.allowFrom = Array.isArray(snap.allow_from) ? snap.allow_from.filter((x) => typeof x === 'string') : [];
  const killChanged = state.kill !== Boolean(snap.kill);
  state.kill = Boolean(snap.kill);

  const before = new Set(state.programs.keys());
  state.programs = new Map((snap.programs || []).map((program) => [program.id, program]));
  for (const id of before) {
    if (!state.programs.has(id)) emit('program.deleted', id);
  }
  state.providers = Array.isArray(snap.providers) ? snap.providers : [];
  state.speech = normalizeSpeech(snap.speech);
  state.approvals = new Map(
    (snap.pending_approvals || []).filter((a) => a.status === 'pending' || !a.status).map((a) => [a.id, a]),
  );
  setTeams(snap.teams);
  const first = !state.ready;
  state.ready = true;

  emit('programs');
  for (const program of state.programs.values()) emit('program', program);
  emit('providers');
  emit('speech');
  emit('approvals');
  if (killChanged || first) emit('kill', state.kill);
}

export function setProviders(providers) {
  state.providers = providers;
  emit('providers');
}

export function setSpeech(speech) {
  state.speech = normalizeSpeech(speech);
  emit('speech');
}

export function setSecrets(secrets) {
  state.secrets = normalizeSecrets(secrets);
  emit('secrets');
}

export function setConn(conn) {
  if (state.conn === conn) return;
  state.conn = conn;
  emit('conn', conn);
}

export function setRoute(route) {
  state.route = route;
  emit('route', route);
}

export function upsertProgram(program) {
  if (!program || program.id == null) return;
  const old = state.programs.get(program.id);
  state.programs.set(program.id, program);
  // A new program, or one whose place changed (another tab reordered): the list order changes.
  if (!old || old.position !== program.position) emit('programs');
  emit('program', program);
}

export function removeProgram(id) {
  const key = Number(id);
  if (!state.programs.delete(key)) return;
  let touched = false;
  for (const [aid, approval] of state.approvals) {
    if (approval.program_id === key) {
      state.approvals.delete(aid);
      touched = true;
    }
  }
  emit('program.deleted', key);
  emit('programs');
  if (touched) emit('approvals');
}

function setTeams(teams) {
  state.teams = { enabled: Boolean(teams?.enabled), needs_you: Number(teams?.needs_you) || 0 };
  emit('teams', state.teams);
}

/** Apply one SSE event. Unknown types are ignored (forward compatible). */
export function applyEvent(type, data) {
  switch (type) {
    case 'program.updated':
      upsertProgram(data.program);
      break;
    case 'program.deleted':
      removeProgram(data.id);
      break;
    case 'programs.reordered':
      applyOrder(data.order);
      break;
    case 'approval.created':
      if (data.approval && (data.approval.status || 'pending') === 'pending') {
        state.approvals.set(data.approval.id, data.approval);
        emit('approvals');
      }
      break;
    case 'approval.resolved':
      if (data.approval && state.approvals.delete(data.approval.id)) emit('approvals');
      break;
    case 'grid.updated':
      if (state.kill !== Boolean(data.kill)) {
        state.kill = Boolean(data.kill);
        emit('kill', state.kill);
      }
      break;
    case 'providers.updated':
      emit('providers.stale');
      break;
    case 'settings.updated':
      setSpeech(data.speech);
      break;
    case 'secrets.updated':
      emit('secrets.stale');
      break;
    case 'brain.updated':
      emit('brain', { program_id: data.program_id ?? null });
      break;
    case 'resources.updated':
      emit('resources', { program_id: data.program_id ?? null });
      break;
    case 'storage.updated':
      emit('storage', { programs: data.programs || [] });
      break;
    case 'gpu.updated':
      emit('gpu');
      break;
    case 'teams.updated':
      setTeams(data);
      break;
    case 'team.chain':
    case 'team.message':
      emit(type, data);
      break;
    case 'template.team':
      if (data.team) emit('template.team', data.team);
      break;
    case 'template.trial':
      emit('template.trial', data.trial || null);
      break;
    case 'message.created':
    case 'message.delta':
    case 'message.updated':
    case 'message.deleted':
      emit(type, data);
      break;
    case 'code.session':
    case 'code.session_deleted':
    case 'code.message':
    case 'code.delta':
    case 'code.changes':
    case 'code.settings':
      emit(type, data);
      break;
    default:
      // admin.<feature>: something changed in an admin feature (SPEC section 13); its open tab reads it again.
      if (type.startsWith('admin.')) emit(type, data);
      break;
  }
}
