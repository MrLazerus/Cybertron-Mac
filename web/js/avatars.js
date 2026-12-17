// Program badge (SPEC Deviations "Program picture"): the coloured square with the initials, or
// the program's picture inside the same frame when it has one (Program.avatar_version).
//
// Pictures are fetched with the session key (an <img src> cannot send it) and shown as blob:
// URLs. One URL per program, made for one avatar_version: every badge of that program shares
// it, so the sidebar, the chat header, every message and the grid tile cost one fetch, and a
// re-render (the grid rebuilds its tiles on every update) costs none. A new version replaces
// the URL (and revokes the old one); removing the picture or deleting the program revokes it.
// Upload: the browser crops any picture to a centred square and draws it at 128x128 on a
// canvas, so a photo of any size goes up as a small PNG; the server checks it again.

import { imageUrl, upload } from './api.js';
import { h, initials, PROGRAM_COLORS } from './dom.js';
import { on } from './store.js';

export const AVATAR_SIZE = 128; // px, the square the browser uploads
export const AVATAR_MAX_BYTES = 200 * 1024; // the server's limit (programs.AVATAR_MAX_BYTES)
export const AVATAR_MAX_SOURCE_BYTES = 50 * 1024 * 1024; // what the browser is asked to decode
export const AVATAR_ACCEPT = 'image/*';
const RETRY_MS = 60 * 1000; // a picture that failed to load is asked for again after this

/** The centred square of a width x height picture: {sx, sy, side}. */
export function cropSquare(width, height) {
  const w = Math.max(0, Math.floor(Number(width) || 0));
  const ht = Math.max(0, Math.floor(Number(height) || 0));
  const side = Math.min(w, ht);
  return { sx: Math.floor((w - side) / 2), sy: Math.floor((ht - side) / 2), side };
}

/**
 * One picture URL per program. load(id, version) → Promise<blob URL>, revoke(url) frees one.
 *   peek(id, version)  the URL when it is loaded for exactly that version, else null
 *   get(id, version)   Promise<URL>; starts a load unless one for that version is under way,
 *                      done, or failed less than RETRY_MS ago. A different version replaces it.
 *   forget(id)         drop (and revoke) whatever is held for the program
 */
export function createAvatarCache(load, revoke, now = () => Date.now()) {
  const entries = new Map(); // id → {version, url, failedAt, job}
  function drop(id) {
    const entry = entries.get(id);
    if (!entry) return;
    entries.delete(id);
    entry.job.then((url) => { if (url) revoke(url); }, () => {});
  }
  return {
    get size() {
      return entries.size;
    },
    peek(id, version) {
      const entry = entries.get(id);
      return entry && entry.version === version ? entry.url : null;
    },
    get(id, version) {
      let entry = entries.get(id);
      if (entry && entry.version === version && !(entry.failedAt && now() - entry.failedAt >= RETRY_MS)) {
        return entry.job;
      }
      drop(id);
      entry = { version, url: null, failedAt: 0, job: null };
      entry.job = Promise.resolve().then(() => load(id, version));
      entry.job.then((url) => {
        if (entries.get(id) === entry) entry.url = url;
      }, () => {
        if (entries.get(id) === entry) entry.failedAt = now() || 1;
      });
      entries.set(id, entry);
      return entry.job;
    },
    forget(id) {
      drop(id);
    },
  };
}

export const avatarPath = (id, version) => `/api/programs/${id}/avatar?v=${encodeURIComponent(version)}`;

// Clock and timer of the badges' retry (replaceable in tests).
export const avatarTiming = {
  now: () => Date.now(),
  later: (fn, ms) => window.setTimeout(fn, ms),
};

// The server answers no-cache + ETag: the browser cache keeps a copy and asks with
// If-None-Match, so even a reload costs a 304 for an unchanged picture.
const pictures = createAvatarCache(
  (id, version) => imageUrl(avatarPath(id, version), { cache: 'default' }),
  (url) => URL.revokeObjectURL(url),
  () => avatarTiming.now(),
);
const wanted = new Map(); // id → the avatar_version last asked for (a retry of an older one stops)
on('program.deleted', (id) => {
  wanted.delete(Number(id));
  pictures.forget(Number(id));
});

/** The badge of a program: initials in its colour, or its picture in the same frame. */
export function avatar(program, size = '') {
  const color = PROGRAM_COLORS.includes(program?.color) ? program.color : 'cyan';
  const node = h('span', { class: ['avatar', `c-${color}`, size], 'aria-hidden': 'true' },
    h('span', { class: 'avatar-text', text: initials(program?.name) }));
  const id = Number(program?.id);
  if (!Number.isInteger(id) || id <= 0) return node;
  const version = typeof program.avatar_version === 'string' ? program.avatar_version : '';
  wanted.set(id, version);
  if (!version) {
    pictures.forget(id); // the picture was removed: free its URL
    return node;
  }
  const img = h('img', { class: 'avatar-img', alt: '', decoding: 'async' });
  img.draggable = false;
  img.addEventListener('error', () => node.classList.remove('has-img'));
  const show = (url) => {
    img.src = url;
    node.classList.add('has-img');
  };
  node.append(img);
  // A failed load shows the initials and asks again after RETRY_MS, for as long as this badge
  // is on the page and still shows the program's current picture: a badge that is kept (the
  // sidebar rebuilds a row's badge only when the name, colour or picture changes) recovers on
  // its own, without a reload.
  const load = () => {
    pictures.get(id, version).then((url) => {
      if (pictures.peek(id, version) === url) show(url);
    }, () => {
      avatarTiming.later(() => {
        if (node.isConnected !== false && wanted.get(id) === version && !node.classList.contains('has-img')) load();
      }, RETRY_MS + 1000);
    });
  };
  const ready = pictures.peek(id, version);
  if (ready) show(ready);
  else load();
  return node;
}

function decodeWithImage(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      URL.revokeObjectURL(url);
      resolve(img);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error('decode failed'));
    };
    img.src = url;
  });
}

const canvasBlob = (canvas, type, quality) => new Promise((resolve) => canvas.toBlob(resolve, type, quality));

/**
 * Any picture the browser can show → the centred square at AVATAR_SIZE px as a PNG Blob (JPEG
 * if a PNG would be over the limit). Rejects with an Error whose message can be shown.
 */
export async function squarePicture(file) {
  if (!file || !file.size) throw new Error('The file is empty.');
  if (file.size > AVATAR_MAX_SOURCE_BYTES) throw new Error('The file is too large to use as a picture (50 MB at most).');
  let source = null;
  try {
    source = typeof createImageBitmap === 'function' ? await createImageBitmap(file) : await decodeWithImage(file);
  } catch {
    try {
      source = await decodeWithImage(file);
    } catch {
      throw new Error('That file is not a picture this browser can open.');
    }
  }
  try {
    const { sx, sy, side } = cropSquare(source.width || source.naturalWidth, source.height || source.naturalHeight);
    if (!side) throw new Error('The picture is empty.');
    const canvas = document.createElement('canvas');
    canvas.width = AVATAR_SIZE;
    canvas.height = AVATAR_SIZE;
    const g = canvas.getContext('2d');
    g.imageSmoothingEnabled = true;
    g.imageSmoothingQuality = 'high';
    g.drawImage(source, sx, sy, side, side, 0, 0, AVATAR_SIZE, AVATAR_SIZE);
    let blob = await canvasBlob(canvas, 'image/png');
    if (!blob || blob.size > AVATAR_MAX_BYTES) blob = await canvasBlob(canvas, 'image/jpeg', 0.9);
    if (!blob || blob.size > AVATAR_MAX_BYTES) throw new Error('The picture could not be made small enough.');
    return blob;
  } finally {
    if (source && typeof source.close === 'function') source.close();
  }
}

/** Upload a prepared picture: resolves with the updated Program. */
export async function uploadAvatar(programId, blob) {
  const res = await upload(`/api/programs/${programId}/avatar`, blob, { method: 'PUT', contentType: blob.type || 'image/png' });
  return res && res.program;
}
