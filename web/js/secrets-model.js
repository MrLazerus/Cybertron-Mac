// Stored secrets (SPEC §4.7): what the pages say about them. No DOM in here, so it can be tested on its own.

/** GET /api/secrets, with something sensible for everything that is missing. */
export function normalizeSecrets(raw) {
  const r = raw && typeof raw === 'object' ? raw : {};
  const list = (value) => (Array.isArray(value) ? value.filter((one) => one && typeof one === 'object') : []);
  return {
    known: ['ready', 'plain', 'locked'].includes(r.state),
    state: String(r.state || ''),
    store: String(r.store || ''),
    message: String(r.message || ''),
    unreadable: list(r.unreadable),
    lost: list(r.lost),
    compacted: r.compacted !== false,
  };
}

/** What the button in the top bar says; '' when there is nothing to do. */
export function secretsAlert(secrets) {
  if (!secrets.known) return '';
  if (secrets.state === 'locked') return 'Secrets locked';
  if (secrets.unreadable.length || secrets.lost.length) return 'Re-enter secrets';
  return secrets.state === 'plain' ? 'Secrets not encrypted' : '';
}

const WHERE = {
  host: 'Their key is in the keystore of your computer (the macOS Keychain, or Windows data protection) and is handed over when Cybertron starts there.',
  local: 'Their key is kept by the system of this machine, outside the database and readable by its administrator only.',
};

const LEFTOVERS = 'Unused parts of the database file, or of the copy that an upgrade keeps, can still hold older values. Cybertron clears them by itself when no program is working; it needs free disk space for that, and a database of more than 1 GB stays as it is.';

export function secretsSummary(secrets) {
  if (secrets.state === 'ready') {
    const where = WHERE[secrets.store] || 'Their key is not stored in the database.';
    return { kind: 'ok', title: 'Encrypted', text: secrets.compacted ? where : `${where} ${LEFTOVERS}` };
  }
  if (secrets.state === 'locked') return { kind: 'error', title: 'Locked', text: secrets.message };
  if (secrets.state === 'plain') return { kind: 'warn', title: 'Not encrypted yet', text: secrets.message };
  return { kind: 'warn', title: 'Unknown', text: 'The server did not say how the secrets are stored.' };
}

/** "Provider DeepSeek: API key" */
export function secretPlace(one) {
  const kind = one.kind === 'provider' ? 'Provider' : 'Resource';
  const fields = Array.isArray(one.fields) ? one.fields.map(String).join(', ') : '';
  return `${kind} ${one.name || one.id || ''}${fields ? `: ${fields}` : ''}`;
}

// --- a resource whose secrets the program does not get --------------------------------------------

/** https://host:port of a web address that a secret can be sent to, or ''. The server checks it again. */
export function webOrigin(location) {
  let url;
  try {
    url = new URL(String(location || '').trim());
  } catch {
    return '';
  }
  return /^https?:$/.test(url.protocol) && url.hostname && !url.username && !url.password ? url.origin : '';
}

export const KEEP_TITLE = 'Keep the secrets from the program';
export const KEEP_HINT = 'Only for a resource whose location is a web address.';

/** The explanation behind the ⓘ. */
export const KEEP_INFO = [
  ['What it does', 'The program can use these secrets, but never sees them. It asks Cybertron to send a request, and Cybertron puts the secret in.'],
  ['What it changes', 'The secrets are no longer variables in the program\'s shell, so its own scripts and command line tools cannot use them. They are sent only to the address of this resource, and never on to another address. Use long ones: a program could recognise a short secret by trying, if the service repeats it in an answer.'],
  ['How to undo it', 'Switch it off, enter the secrets again and save. They have to be entered again so that nobody can get at a stored secret just by switching this off.'],
];

export function keepQuestion(on, location) {
  return on ? {
    title: 'Keep these secrets from the program?',
    message: `The program can then use them only for requests to ${webOrigin(location)} that Cybertron sends for it.`,
    detail: 'Scripts and commands of the program that use these variables stop working. You can switch this off again. It takes effect when you save.',
    confirmLabel: 'Keep them from the program',
  } : {
    title: 'Give these secrets to the program?',
    message: 'They become variables in its shell, where the program and everything it runs can read them.',
    detail: 'You have to enter the secrets of this resource again. It takes effect when you save.',
    confirmLabel: 'Give them to the program',
  };
}

// --- "Always allow" for requests with a secret -------------------------------------------------------

export const REQUEST_TOOL = 'secret_http_request';

/** The id of the resource that an entry of allowed_tools is for, or null. */
export function grantResource(name) {
  const match = /^secret_http_request@(\d+)-/.exec(String(name || ''));
  return match ? Number(match[1]) : null;
}
