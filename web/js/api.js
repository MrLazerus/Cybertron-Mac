// Fetch wrapper for the control server API (SPEC §4.3).
// - JSON in/out, errors surface as ApiError with the server's {"error": "..."} message.
// - Every mutating request carries X-Cybertron: 1 (CSRF header).
// - Login mode (SPEC §4.1) comes from GET /api/auth, see fetchAuth():
//     "none" (the default)  there is no login. No cookie, no session key, no storage use,
//                           never a redirect to the login page.
//     "password"            the rest of this list.
// - A 401 anywhere means the session is gone: go to the login screen once.
// - Session key (password mode): the cookie alone is not the session. Browsers send cookies to
//   every port of the host, so a web server started by a program on another port would receive
//   it. Login returns a second secret, kept in this origin's storage (scoped to host AND port),
//   which goes into X-Cybertron-Key on every request. URLs that cannot carry a header (the VNC
//   WebSocket, downloads) get a one-time ticket; images are fetched and shown as blob: URLs.

import { storage } from './dom.js';

export class ApiError extends Error {
  constructor(status, message, data = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

const LOGIN_URL = '/login.html';
const KEY_STORE = 'cybertron.session-key';
const KEY_HEADER = 'X-Cybertron-Key';
let memoryKey = null; // fallback when storage is blocked: lasts until the page is left
let mode = null; // null until fetchAuth() has asked the server: 'none' | 'password'

/** 'none' (no login), 'password', or null while the server has not been asked yet. */
export function authMode() {
  return mode;
}

export function setAuthMode(value) {
  mode = value === 'none' ? 'none' : 'password';
}

/** The stored session key, or null. Read on every request: another tab may have signed in. */
export function sessionKey() {
  if (mode !== 'password') return null; // no login (or not known yet): storage is not touched
  const stored = storage.get(KEY_STORE, null);
  if (typeof stored === 'string' && stored) return stored;
  return memoryKey;
}

/** Remember the key from a login/setup/password reply. False if it cannot survive a page load. */
export function setSessionKey(key) {
  if (mode === 'none') return true; // no login: nothing to keep
  if (typeof key !== 'string' || !key) return true; // server did not bind the session
  memoryKey = key;
  return storage.put(KEY_STORE, key);
}

export function clearSessionKey() {
  memoryKey = null;
  if (mode === 'none') return;
  storage.remove(KEY_STORE);
}

/** Headers that authenticate a request beyond the cookie. */
export function authHeaders() {
  const key = sessionKey();
  return key ? { [KEY_HEADER]: key } : {};
}

function forgetKeyIfStill(sent) {
  // Only the key this request was sent with: another tab may have signed in again meanwhile.
  if (sent && sessionKey() === sent) clearSessionKey();
}
let redirecting = false;
let unauthorizedHandler = () => {
  // Without a login there is nothing to sign in to: a 401 is an error like any other (the
  // caller shows it); sending the browser to the login page would only bounce it back here.
  if (mode === 'none') return;
  if (redirecting) return;
  redirecting = true;
  // Keep a deep link (#/program/3/chat) across the login, as login.js does on the way back.
  window.location.replace(`${LOGIN_URL}${window.location.hash || ''}`);
};

/** Override what happens on 401 (login.js uses this to stay on the page). */
export function onUnauthorized(fn) {
  unauthorizedHandler = fn;
}

export function handleUnauthorized() {
  unauthorizedHandler();
}

function statusMessage(status) {
  if (status === 0) return 'Cannot reach the Grid. Check that the VM is running.';
  if (status === 401) {
    return mode === 'none'
      ? 'The Grid refused the request (401) although it has no login. Reload the page.'
      : 'Session expired. Sign in again.';
  }
  if (status === 403) return 'Request refused by the Grid.';
  if (status === 404) return 'Not found.';
  if (status === 409) return 'The Grid refused: conflicting state.';
  if (status === 413) return 'Too large.';
  if (status === 429) return 'Too many attempts. Wait a minute and try again.';
  if (status >= 500) return `The Grid reported an internal error (${status}).`;
  return `Request failed (${status}).`;
}

async function parseBody(res) {
  if (res.status === 204) return null;
  const type = res.headers.get('Content-Type') || '';
  if (type.includes('application/json')) {
    try {
      return await res.json();
    } catch {
      return null;
    }
  }
  const text = await res.text();
  return text ? { text } : null;
}

/**
 * request('POST', '/api/programs', {json: {...}})
 * options: json (object → JSON body), form (FormData → multipart body; the browser writes the
 * Content-Type with its boundary), body (raw BodyInit), contentType, signal, quiet401, keepalive
 */
export async function request(method, path, options = {}) {
  const headers = { Accept: 'application/json' };
  const init = { method, headers, credentials: 'same-origin', cache: 'no-store' };
  if (method !== 'GET' && method !== 'HEAD') headers['X-Cybertron'] = '1';
  const sentKey = sessionKey();
  if (sentKey) headers[KEY_HEADER] = sentKey;
  if (options.json !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(options.json);
  } else if (options.form !== undefined) {
    init.body = options.form;
  } else if (options.body !== undefined) {
    headers['Content-Type'] = options.contentType || 'application/octet-stream';
    init.body = options.body;
  }
  if (options.signal) init.signal = options.signal;
  if (options.keepalive) init.keepalive = true;

  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    if (err && err.name === 'AbortError') throw err;
    throw new ApiError(0, statusMessage(0));
  }
  const data = await parseBody(res);
  if (res.ok) return data;
  if (res.status === 401 && !options.quiet401) {
    forgetKeyIfStill(sentKey);
    handleUnauthorized();
  }
  const message = (data && typeof data.error === 'string' && data.error) || statusMessage(res.status);
  throw new ApiError(res.status, message, data);
}

/**
 * GET /api/auth and learn the login mode from it. The first request carries no session key
 * (the mode is not known yet, and in "none" mode storage must not be read at all); with a
 * password login it is repeated with the key, because a key-bound session only counts as
 * authenticated when its key is presented.
 * Resolves with {setup_required, authenticated, auth}.
 */
export async function fetchAuth(options = {}) {
  mode = null;
  let auth = await request('GET', '/api/auth', options);
  setAuthMode(auth && auth.auth === 'none' ? 'none' : 'password');
  if (mode === 'password' && auth && !auth.authenticated && sessionKey()) {
    auth = await request('GET', '/api/auth', options);
  }
  return auth;
}

export const api = {
  get: (path, options) => request('GET', path, options),
  post: (path, json = {}, options = {}) => request('POST', path, { ...options, json }),
  put: (path, json = {}, options = {}) => request('PUT', path, { ...options, json }),
  postForm: (path, form, options = {}) => request('POST', path, { ...options, form }),
  del: (path, options) => request('DELETE', path, options),
};

/**
 * Memory, CPU load and disk of the grid machine (GET /api/host, SPEC 4.3). Never shows an error
 * toast: callers poll it and show a dash when it fails.
 */
export function fetchHost(options = {}) {
  return request('GET', '/api/host', { ...options, quiet401: true });
}

/** Build a path with query parameters; skips null/undefined values. */
export function withQuery(path, params) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value !== null && value !== undefined) query.set(key, String(value));
  }
  const text = query.toString();
  return text ? `${path}?${text}` : path;
}

/** The API sometimes wraps single objects ({"program": {...}}); accept both shapes. */
export function unwrap(data, key) {
  if (data && typeof data === 'object' && !Array.isArray(data) && key in data) return data[key];
  return data;
}

/** Lists arrive as {"<key>": [...]}; tolerate a bare array too. */
export function listOf(data, key) {
  if (Array.isArray(data)) return data;
  if (data && Array.isArray(data[key])) return data[key];
  return [];
}

/**
 * Raw upload with progress (fetch has no upload progress events).
 * Resolves with the parsed JSON response; rejects with ApiError.
 * method/contentType default to the Files upload (PUT, octet-stream); the brain zip import
 * posts application/zip.
 */
export function upload(path, blob, { onProgress, signal, method = 'PUT', contentType = 'application/octet-stream' } = {}) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(method, path);
    xhr.setRequestHeader('X-Cybertron', '1');
    const sentKey = sessionKey();
    if (sentKey) xhr.setRequestHeader(KEY_HEADER, sentKey);
    xhr.setRequestHeader('Content-Type', contentType);
    xhr.setRequestHeader('Accept', 'application/json');
    xhr.responseType = 'text';
    if (onProgress) {
      xhr.upload.addEventListener('progress', (e) => {
        if (e.lengthComputable) onProgress(e.loaded / e.total);
      });
    }
    xhr.addEventListener('load', () => {
      let data = null;
      try {
        data = xhr.responseText ? JSON.parse(xhr.responseText) : null;
      } catch {
        data = null;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(data);
        return;
      }
      if (xhr.status === 401) {
        forgetKeyIfStill(sentKey);
        handleUnauthorized();
      }
      const message = (data && typeof data.error === 'string' && data.error) || statusMessage(xhr.status);
      reject(new ApiError(xhr.status, message, data));
    });
    xhr.addEventListener('error', () => reject(new ApiError(0, statusMessage(0))));
    xhr.addEventListener('abort', () => reject(new DOMException('Upload cancelled', 'AbortError')));
    if (signal) signal.addEventListener('abort', () => xhr.abort(), { once: true });
    xhr.send(blob);
  });
}

/**
 * A URL for something that cannot send headers (WebSocket, download navigation): the same URL
 * with a one-time ticket appended. Tickets are single-use and short-lived, so ask right before
 * use and again for every reconnect. Without a session key the URL is returned unchanged.
 */
export async function ticketUrl(url) {
  if (!sessionKey()) return url;
  const path = url.split('?')[0].split('#')[0];
  const res = await request('POST', '/api/ticket', { json: { path } });
  if (!res || typeof res.ticket !== 'string') throw new ApiError(0, 'The Grid did not issue a ticket.');
  const param = typeof res.param === 'string' && res.param ? res.param : 'ticket';
  return `${url}${url.includes('?') ? '&' : '?'}${param}=${encodeURIComponent(res.ticket)}`;
}

/**
 * Fetch an image with the session key and return a blob: URL for <img src>. The caller revokes
 * it (URL.revokeObjectURL) when the image is replaced. Rejects with ApiError.
 */
export async function imageUrl(path, { signal, cache = 'no-store' } = {}) {
  let res;
  try {
    res = await fetch(path, { headers: authHeaders(), credentials: 'same-origin', cache, signal });
  } catch (err) {
    if (err && err.name === 'AbortError') throw err;
    throw new ApiError(0, statusMessage(0));
  }
  if (!res.ok) throw new ApiError(res.status, statusMessage(res.status));
  const blob = await res.blob();
  if (!/^image\//.test(blob.type)) throw new ApiError(res.status, 'Not an image.');
  return URL.createObjectURL(blob);
}

/** Start a browser download of an /api URL (ticketed when the session has a key). */
export async function download(url, name) {
  const href = await ticketUrl(url);
  const a = document.createElement('a');
  a.href = href;
  if (name) a.download = name;
  a.hidden = true;
  document.body.append(a);
  a.click();
  a.remove();
}

export const errorText = (err) => (err && err.message) || 'Something went wrong.';
