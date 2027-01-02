// Resource drafts: the editable copy of a Resource (SPEC §4.2) the resource editor works on,
// and its way back to the PUT body. No DOM in here, so it can be tested on its own.
//
// Secrets are write-only everywhere: the server returns names with "" values. A stored secret
// is sent back as "" (= keep it); a name left out is removed.

import { webOrigin } from './secrets-model.js';

export const KINDS = [
  ['url', 'URL / web app'],
  ['ssh', 'SSH host'],
  ['smb', 'SMB / file share'],
  ['api', 'API'],
  ['database', 'Database'],
  ['note', 'Note'],
  ['mcp', 'MCP server'],
];
const KIND_LABELS = new Map(KINDS);
export const kindLabel = (kind) => KIND_LABELS.get(kind) || String(kind || 'note');

export const TIMEOUT_DEFAULT = 60;
export const TIMEOUT_MIN = 5;
export const TIMEOUT_MAX = 600;
const ENV_KEY_RE = /^[A-Z_][A-Z0-9_]*$/;
const HEADER_NAME_RE = /^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$/;

let localKey = 0;

const secretRows = (names) => Array.from(new Set(names || [])).map((name) => ({ name: String(name), value: '', stored: true }));

/** Read-only connection state of an MCP resource, as the server last reported it. */
export function mcpState(mcp) {
  const m = mcp && typeof mcp === 'object' ? mcp : {};
  return {
    status: ['ok', 'error', 'untested'].includes(m.status) ? m.status : 'untested',
    lastError: String(m.last_error || ''),
    fetchedAt: m.fetched_at || null,
    server: m.server && typeof m.server === 'object' ? m.server : null,
    tools: Array.isArray(m.tools) ? m.tools.filter((t) => t && typeof t.name === 'string') : [],
    // Tools whose definition differs from the accepted one (not offered until accepted).
    changed: Array.isArray(m.changed_tools) ? m.changed_tools.filter((n) => typeof n === 'string') : [],
    dropped: Number(m.dropped_tools) || 0,
    slug: m.slug || '',
    // Command servers run once per program: the program whose instance this state describes.
    stateProgram: Number.isInteger(m.state_program_id) ? m.state_program_id : null,
  };
}

/**
 * The program a shared command server is tested as. The choice belongs to one card (draft):
 * the one made there, else the program whose state is shown, else the first program.
 * `programs` is [{id, name}]; returns an id or null (no programs). Never part of the PUT body.
 */
export function pickTestProgram(draft, programs) {
  const ids = (programs || []).map((b) => b.id);
  if (ids.includes(draft.testProgram)) return draft.testProgram;
  if (ids.includes(draft.state?.stateProgram)) return draft.state.stateProgram;
  return ids.length ? ids[0] : null;
}

/** After the list was reloaded: each card keeps the program chosen on it (by id, else name). */
export function keepTestPrograms(before, after) {
  const picks = new Map();
  for (const d of before) {
    if (d.testProgram == null) continue;
    picks.set(d.id != null ? `i:${d.id}` : `n:${d.name.trim()}`, d.testProgram);
  }
  for (const d of after) {
    const pick = picks.get(`i:${d.id}`) ?? picks.get(`n:${d.name}`);
    if (pick != null) d.testProgram = pick;
  }
  return after;
}

const LOOPBACK_RE = /^(localhost|.*\.localhost|127(\.\d{1,3}){3}|\[::1\])$/i;

/**
 * True for an address on this machine with a port of 1024 or above: any program on the VM may
 * listen there while the real server is down, and would then be sent the secret headers.
 */
export function localPortRisk(url) {
  let parts;
  try {
    parts = new URL(String(url || '').trim());
  } catch {
    return false;
  }
  if (!/^https?:$/.test(parts.protocol) || !LOOPBACK_RE.test(parts.hostname)) return false;
  const port = parts.port ? Number(parts.port) : (parts.protocol === 'https:' ? 443 : 80);
  return port >= 1024;
}

export function toDraft(resource = {}) {
  const m = resource.mcp && typeof resource.mcp === 'object' ? resource.mcp : {};
  return {
    key: `r${localKey += 1}`,
    id: resource.id ?? null,
    testProgram: null, // shared command servers: the program chosen in "Test as program"
    // Shared resources: who it is shared with (null = every program, else program ids). Saved
    // with its own request (PUT …/audience) once the resource exists; a new one sends it in the
    // list PUT, so it is never shared with everyone first.
    audience: Array.isArray(resource.audience) ? resource.audience.slice() : null,
    name: resource.name || '',
    kind: resource.kind || 'url',
    location: resource.location || '',
    notes: resource.notes || '',
    env: secretRows(resource.env_keys || Object.keys(resource.env || {})),
    keep: resource.delivery === 'server', // the program never gets the values (secrets-model.js)
    stored: { keep: resource.delivery === 'server', origin: webOrigin(resource.location) },
    mcp: {
      transport: m.transport === 'stdio' ? 'stdio' : 'http',
      enabled: m.enabled !== false,
      timeout: String(m.timeout_seconds ?? TIMEOUT_DEFAULT),
      url: m.url || '',
      headers: secretRows(m.header_keys || Object.keys(m.headers || {})),
      verifyTls: m.verify_tls !== false,
      command: m.command || '',
      args: Array.isArray(m.args) ? m.args.join('\n') : '',
      env: secretRows(m.env_keys || Object.keys(m.env || {})),
      cwd: m.cwd || '',
      disabled: new Set(Array.isArray(m.disabled_tools) ? m.disabled_tools : []),
    },
    state: mcpState(m),
  };
}

/** One argument per line; blank lines are dropped, inner spaces are kept. */
export const parseArgs = (text) => String(text || '').split('\n').map((line) => line.replace(/\r$/, '')).filter((line) => line.trim() !== '');

function checkSecrets(rows, where, { pattern, what, needValue }) {
  const seen = new Set();
  for (const entry of rows) {
    if (!pattern.test(entry.name)) return `"${entry.name || '(empty)'}" in ${where} is not a valid ${what}.`;
    const key = what === 'header name' ? entry.name.toLowerCase() : entry.name;
    if (seen.has(key)) return `${entry.name} is listed twice in ${where}.`;
    if (!entry.stored && !entry.value && needValue) return `Give ${entry.name} in ${where} a value, or remove it.`;
    seen.add(key);
  }
  return '';
}

/** '' when the drafts can be saved, otherwise what to fix first. */
export function validateDrafts(drafts) {
  for (const draft of drafts) {
    const where = draft.name.trim();
    if (!where) return 'Every resource needs a name.';
    let problem = checkSecrets(draft.env, where, { pattern: ENV_KEY_RE, what: 'variable name (A-Z, 0-9, _)', needValue: true });
    if (problem) return problem;
    if (draft.kind !== 'mcp' && draft.keep && !webOrigin(draft.location)) {
      return `${where} keeps its secrets from the program, so its location must be a web address (https://…), without a user name or password in it.`;
    }
    const again = reenter(draft).filter((entry) => !entry.value).map((entry) => entry.name);
    if (again.length) {
      return `Enter ${again.join(', ')} of ${where} again: ${keeps(draft) ? 'its address changed, and the stored secret is never sent to another one.' : 'a secret that was kept from the program is not handed over to it.'}`;
    }
    if (draft.kind !== 'mcp') continue;
    const m = draft.mcp;
    const timeout = Number(m.timeout);
    if (!Number.isInteger(timeout) || timeout < TIMEOUT_MIN || timeout > TIMEOUT_MAX) {
      return `The timeout of ${where} must be a whole number of seconds from ${TIMEOUT_MIN} to ${TIMEOUT_MAX}.`;
    }
    if (m.transport === 'http') {
      if (!/^https?:\/\/[^\s/]+/i.test(m.url.trim())) return `The URL of ${where} must start with http:// or https://.`;
      problem = checkSecrets(m.headers, where, { pattern: HEADER_NAME_RE, what: 'header name', needValue: true });
    } else {
      if (!m.command.trim()) return `${where} needs a command to run.`;
      problem = checkSecrets(m.env, where, { pattern: ENV_KEY_RE, what: 'variable name (A-Z, 0-9, _)', needValue: true });
    }
    if (problem) return problem;
  }
  return '';
}

const keeps = (draft) => draft.kind !== 'mcp' && draft.keep;

/** The stored secrets that have to be entered again: kept from the program until now, and that or the address changes. */
export function reenter(draft) {
  const was = draft.stored;
  if (!was || !was.keep || (keeps(draft) && webOrigin(draft.location) === was.origin)) return [];
  return draft.env.filter((entry) => entry.stored);
}

function draftAudience(audience, programs) {
  if (!Array.isArray(audience)) return null;
  if (!programs) return audience.slice();
  const known = new Set(programs.map((b) => Number(b.id)));
  return audience.filter((id) => known.has(Number(id)));
}

const secretObject = (rows) => Object.fromEntries(rows.map((e) => [e.name, e.value]));

/** The Resource object for PUT …/resources (shared: for PUT /api/resources/shared). */
export function toPayload(draft, { shared = false, programs = null } = {}) {
  const out = {
    name: draft.name.trim(),
    kind: draft.kind,
    location: draft.kind === 'mcp' ? '' : draft.location.trim(),
    notes: draft.notes.trim(),
    env: secretObject(draft.env),
  };
  // Left out when nothing is or was kept from the program.
  if (keeps(draft)) out.delivery = 'server';
  else if (draft.stored.keep) out.delivery = 'program';
  if (draft.id != null) out.id = draft.id;
  // Only a new resource carries its audience in the list PUT; a stored one keeps the audience
  // saved with "Shared with" (the key is left out, so the server keeps it).
  // `programs` (the current ones, [{id}]) drops ids of programs deleted while the draft was
  // open, which the server would refuse (as audience.liveAudience does for the dialog).
  else if (shared) out.audience = draftAudience(draft.audience, programs);
  if (draft.kind === 'mcp') {
    const m = draft.mcp;
    const mcp = {
      transport: m.transport,
      enabled: m.enabled,
      timeout_seconds: Number(m.timeout),
      disabled_tools: Array.from(m.disabled),
    };
    if (m.transport === 'http') {
      Object.assign(mcp, { url: m.url.trim(), headers: secretObject(m.headers), verify_tls: m.verifyTls });
    } else {
      Object.assign(mcp, { command: m.command.trim(), args: parseArgs(m.args), env: secretObject(m.env), cwd: m.cwd.trim() });
    }
    out.mcp = mcp;
  }
  return out;
}

/** Short facts about an MCP resource for list rows: transport, where, how many tools. */
export function mcpFacts(draft) {
  const m = draft.mcp;
  const on = draft.state.tools.filter((t) => !m.disabled.has(t.name)).length;
  const total = draft.state.tools.length;
  let tools = 'tools unknown';
  if (draft.state.status !== 'untested' || total) tools = on === total ? `${total} tool${total === 1 ? '' : 's'}` : `${on} of ${total} tools`;
  return {
    transport: m.transport === 'stdio' ? 'Command' : 'HTTP',
    target: m.transport === 'stdio' ? m.command : m.url,
    tools,
    status: !m.enabled ? 'off' : draft.state.status,
  };
}

export const MCP_STATUS_LABEL = { ok: 'Connected', error: 'Error', untested: 'Not tested', off: 'Switched off' };
