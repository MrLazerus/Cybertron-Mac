// DOM helpers. Dynamic text always goes through textContent / text nodes, never HTML strings,
// and styling goes through classes or CSSOM (the CSP forbids style="" attributes).

const SVG_NS = 'http://www.w3.org/2000/svg';

export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

// Attributes that must be set with setAttribute because the matching DOM property is read-only
// or behaves differently.
const ATTR_ONLY = new Set(['list', 'form', 'role', 'for', 'colspan', 'rowspan', 'maxlength', 'minlength']);

function appendKids(node, kids) {
  for (const kid of kids) {
    if (kid == null || kid === false || kid === true) continue;
    if (Array.isArray(kid)) appendKids(node, kid);
    else node.append(kid instanceof Node ? kid : String(kid));
  }
}

/**
 * Create an element. props: class (string | array), dataset, text, on<Event> handlers,
 * DOM properties (value, checked, disabled, hidden, ...) and attributes (aria-*, data-*, role).
 */
export function h(tag, props, ...kids) {
  const node = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value == null || value === false) {
        continue;
      }
      if (key === 'style') {
        throw new Error('style attributes are forbidden by the CSP; use a class');
      } else if (key === 'class') {
        node.className = Array.isArray(value) ? value.filter(Boolean).join(' ') : value;
      } else if (key === 'dataset') {
        Object.assign(node.dataset, value);
      } else if (key === 'text') {
        node.textContent = String(value);
      } else if (key.startsWith('on') && typeof value === 'function') {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (key.includes('-') || ATTR_ONLY.has(key)) {
        node.setAttribute(key, value === true ? '' : String(value));
      } else if (key in node) {
        node[key] = value;
      } else {
        node.setAttribute(key, value === true ? '' : String(value));
      }
    }
  }
  appendKids(node, kids);
  return node;
}

/** Append children like h() does: skips null/false, flattens arrays. Prefer this to
 *  Element.append, which would render null as the text "null". */
export function add(node, ...kids) {
  appendKids(node, kids);
  return node;
}

export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
  return node;
}

export function replace(node, ...kids) {
  clear(node);
  appendKids(node, kids);
  return node;
}

// 24x24 stroke icons. Paths only; built with createElementNS so no markup strings are parsed.
const ICONS = {
  grid: ['M4 4h6v6H4z', 'M14 4h6v6h-6z', 'M4 14h6v6H4z', 'M14 14h6v6h-6z'],
  settings: ['M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6z', 'M19 12l2-1-2-4-2 1-2-1.2V4h-6v2.8L7 8 5 7l-2 4 2 1v0l-2 1 2 4 2-1 2 1.2V20h6v-2.8l2-1.2 2 1 2-4z'],
  plus: ['M12 5v14', 'M5 12h14'],
  search: ['M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14z', 'M16 16l4.5 4.5'],
  send: ['M4 12l16-8-6 16-3-7z', 'M11 13l9-9'],
  stop: ['M6 6h12v12H6z'],
  mic: ['M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3z', 'M5.5 11.5a6.5 6.5 0 0 0 13 0', 'M12 18v3', 'M9 21h6'],
  pause: ['M8 5v14', 'M16 5v14'],
  play: ['M7 5l12 7-12 7z'],
  reset: ['M4 12a8 8 0 1 0 2.5-5.8', 'M4 4v5h5'],
  monitor: ['M3 5h18v11H3z', 'M8 20h8', 'M12 16v4'],
  expand: ['M4 9V4h5', 'M20 9V4h-5', 'M4 15v5h5', 'M20 15v5h-5'],
  shrink: ['M9 4v5H4', 'M15 4v5h5', 'M9 20v-5H4', 'M15 20v-5h5'],
  close: ['M6 6l12 12', 'M18 6L6 18'],
  restart: ['M20 12a8 8 0 1 1-2.5-5.8', 'M20 4v5h-5'],
  clipboard: ['M8 5h8v3H8z', 'M8 6H6v14h12V6h-2'],
  terminal: ['M3 5h18v14H3z', 'M7 10l3 2.5L7 15', 'M12 15h5'],
  file: ['M6 3h8l4 4v14H6z', 'M14 3v4h4'],
  globe: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z', 'M3 12h18', 'M12 3c3 3 3 15 0 18', 'M12 3c-3 3-3 15 0 18'],
  cursor: ['M6 4l12 7-5 1.5L11 18z'],
  brain: ['M9 4a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 2 5 3 3 0 0 0 6 0V7a3 3 0 0 0-3-3z', 'M15 4a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-2 5 3 3 0 0 1-6 0'],
  info: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z', 'M12 11v6', 'M12 7.500v.5'],
  team: ['M12 3.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z', 'M5.5 15.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z', 'M18.5 15.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z', 'M12 8.5V12', 'M5.5 15.5V12h13v3.5'],
  question: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z', 'M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.4-1 .9-1 1.7', 'M12 16.5v.5'],
  check: ['M5 12.5l4.5 4.5L19 7.5'],
  chevron: ['M9 6l6 6-6 6'],
  upload: ['M12 16V5', 'M7 9.5L12 5l5 4.5', 'M5 19h14'],
  download: ['M12 5v11', 'M7 11.5l5 4.5 5-4.5', 'M5 19h14'],
  folder: ['M3 6h7l2 2h9v11H3z'],
  trash: ['M5 7h14', 'M9 7V4h6v3', 'M7 7l1 13h8l1-13'],
  warn: ['M12 4l9 16H3z', 'M12 10v5', 'M12 17.5v.5'],
  chip: ['M7 7h10v10H7z', 'M10 10h4v4h-4z', 'M9 3v4', 'M15 3v4', 'M9 17v4', 'M15 17v4', 'M3 9h4', 'M3 15h4', 'M17 9h4', 'M17 15h4'],
  bolt: ['M13 3L5 13h6l-1 8 8-10h-6z'],
  clock: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z', 'M12 7v5l3.5 2'],
  key: ['M8 11a4 4 0 1 0 0 .01', 'M12 11h9', 'M17 11v3', 'M20 11v2'],
  power: ['M12 3v9', 'M7 6.5a7 7 0 1 0 10 0'],
  hand: ['M8 12V5.5a1.5 1.5 0 0 1 3 0V11', 'M11 11V4.5a1.5 1.5 0 0 1 3 0V11', 'M14 11V6a1.5 1.5 0 0 1 3 0v8a6 6 0 0 1-6 6c-3 0-4-1.500-6-5l-1.500-2.500a1.500 1.500 0 0 1 2.500-1.500L8 13'],
  eye: ['M2 12s3.500-6 10-6 10 6 10 6-3.500 6-10 6S2 12 2 12z', 'M12 9.500a2.500 2.500 0 1 0 0 5 2.500 2.500 0 0 0 0-5z'],
  shield: ['M12 3l8 3v6c0 4.500-3.500 7.500-8 9-4.500-1.500-8-4.500-8-9V6z'],
  list: ['M8 6h12', 'M8 12h12', 'M8 18h12', 'M4 6h.5', 'M4 12h.5', 'M4 18h.5'],
  edit: ['M4 20h4L19 9l-4-4L4 16z', 'M13.500 6.500l4 4'],
  logout: ['M10 4H5v16h5', 'M14 8l4 4-4 4', 'M18 12H9'],
  plug: ['M9 3v5', 'M15 3v5', 'M6 8h12v3a6 6 0 0 1-12 0z', 'M12 17v4'],
  image: ['M4 5h16v14H4z', 'M4 16l4.5-4.5 4 4 2.5-2.5 5 5', 'M15 9.5a1 1 0 1 0 0 .01'],
  link: ['M10 14a4 4 0 0 0 5.500 0l3-3a4 4 0 0 0-5.500-5.500l-1 1', 'M14 10a4 4 0 0 0-5.500 0l-3 3a4 4 0 0 0 5.500 5.500l1-1'],
  back: ['M15 6l-6 6 6 6'],
  // One for each ready-made team (templates-model.js says which).
  code: ['M8 7l-5 5 5 5', 'M16 7l5 5-5 5', 'M14 4.500l-4 15'],
  chart: ['M4 4v16h16', 'M8.500 16v-4', 'M12.500 16V7.500', 'M16.500 16v-6'],
  flask: ['M9 3h6', 'M10 3v6l-5 9a2 2 0 0 0 1.800 3h10.400a2 2 0 0 0 1.800-3l-5-9V3', 'M7.800 14h8.400'],
  megaphone: ['M4 10v4h3l9 5V5l-9 5z', 'M19 9.500a4 4 0 0 1 0 5', 'M8 14.500l1.500 5.500H12l-1.300-4'],
  film: ['M4 9h16v11H4z', 'M4 9l1.500-5H20v5', 'M10 4L8.500 9', 'M15 4l-1.500 5'],
  target: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z', 'M12 7.500a4.500 4.500 0 1 0 0 9 4.500 4.500 0 0 0 0-9z', 'M12 11.800v.4'],
  headset: ['M4 14v-2a8 8 0 0 1 16 0v2', 'M4 13h3v6H5.500A1.500 1.500 0 0 1 4 17.500z', 'M20 13h-3v6h1.500a1.500 1.500 0 0 0 1.500-1.500z', 'M18.500 19a4 3 0 0 1-4 2.500H13'],
  calculator: ['M6 3h12v18H6z', 'M9 6.500h6v3H9z', 'M9.500 13h.5', 'M14 13h.5', 'M9.500 17h.5', 'M14 17h.5'],
  scales: ['M12 4v16', 'M8 20h8', 'M5 7h14', 'M5 7l-3 7a3 3 0 0 0 6 0z', 'M19 7l-3 7a3 3 0 0 0 6 0z'],
  people: ['M9 5a3 3 0 1 0 0 6 3 3 0 0 0 0-6z', 'M3 20a6 6 0 0 1 12 0', 'M16 5.400a3 3 0 0 1 0 5.200', 'M17.500 14.500A6 6 0 0 1 21 20'],
  board: ['M4 4h16v16H4z', 'M9.300 4v16', 'M14.700 4v16', 'M6.200 8h1', 'M11.500 8h1', 'M11.500 12h1', 'M16.900 8h1'],
  cart: ['M3 4h3l2.500 11H18l2-8H6.700', 'M9.500 19a1 1 0 1 0 0 .01', 'M17 19a1 1 0 1 0 0 .01'],
  briefcase: ['M3 8h18v11H3z', 'M9 8V5h6v3', 'M3 13h18', 'M12 12v2'],
  server: ['M4 4h16v6H4z', 'M4 14h16v6H4z', 'M7.500 7h.5', 'M7.500 17h.5', 'M12 7h5', 'M12 17h5'],
  windows: ['M4 6l7-1v6.500H4z', 'M13 4.700l7-1v7.800h-7z', 'M4 13.500h7V19l-7-1z', 'M13 13.500h7v6.800l-7-1z'],
};

export function icon(name, cls = '') {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('class', `icon ${cls}`.trim());
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  for (const d of ICONS[name] || ICONS.question) {
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', d);
    svg.append(path);
  }
  return svg;
}

export const hasIcon = (name) => Object.prototype.hasOwnProperty.call(ICONS, name);

/** Button with an optional icon; label is always present for assistive tech. */
export function button(label, { icon: iconName, cls = '', title, onClick, type = 'button', iconOnly = false, disabled = false } = {}) {
  const btn = h('button', { type, class: cls, title: title || (iconOnly ? label : null), disabled });
  if (iconName) btn.append(icon(iconName));
  if (iconOnly) {
    btn.setAttribute('aria-label', label);
    btn.classList.add('icon-btn');
  } else {
    btn.append(h('span', { class: 'btn-label', text: label }));
  }
  if (onClick) btn.addEventListener('click', onClick);
  return btn;
}

/** Run an async action from a button: disables it, marks it busy, always re-enables. */
export async function busy(btn, fn) {
  if (btn.disabled) return undefined;
  const focused = document.activeElement === btn;
  btn.disabled = true;
  btn.classList.add('is-busy');
  try {
    return await fn();
  } finally {
    btn.disabled = false;
    btn.classList.remove('is-busy');
    // A disabled button loses the focus; give it back unless it has gone somewhere else.
    if (focused && document.activeElement === document.body) btn.focus({ preventScroll: true });
  }
}

export function parseTime(iso) {
  if (!iso) return null;
  // Server timestamps are UTC; tolerate a missing zone designator.
  const text = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso.replace(' ', 'T')}Z`;
  const date = new Date(text);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function relTime(iso) {
  const date = parseTime(iso);
  if (!date) return '';
  const secs = Math.round((Date.now() - date.getTime()) / 1000);
  if (secs < 0) {
    const ahead = -secs;
    if (ahead < 60) return 'in <1m';
    if (ahead < 3600) return `in ${Math.round(ahead / 60)}m`;
    if (ahead < 86400) return `in ${Math.round(ahead / 3600)}h`;
    return `in ${Math.round(ahead / 86400)}d`;
  }
  if (secs < 45) return 'now';
  if (secs < 3600) return `${Math.max(1, Math.round(secs / 60))}m`;
  if (secs < 86400) return `${Math.round(secs / 3600)}h`;
  if (secs < 7 * 86400) return `${Math.round(secs / 86400)}d`;
  return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

/** "just now" | "5m ago" | "Dec 3" — for sentences such as "Last run …". */
export function ago(iso) {
  const text = relTime(iso);
  if (!text) return '';
  if (text === 'now') return 'just now';
  return /^\d+[mhd]$/.test(text) ? `${text} ago` : text;
}

export function clockTime(iso) {
  const date = parseTime(iso);
  if (!date) return '';
  const sameDay = new Date().toDateString() === date.toDateString();
  const time = date.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
  return sameDay ? time : `${date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })} ${time}`;
}

export function fullTime(iso) {
  const date = parseTime(iso);
  return date ? date.toLocaleString() : '';
}

export function bytes(n) {
  if (n == null || Number.isNaN(Number(n))) return '';
  const value = Number(n);
  if (value < 1024) return `${value} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let v = value / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v >= 10 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

/** A size on a disk, in the units that disks are sold in: 21500000000 → '21.5 GB'. The server writes the same
 *  (storage.py, size_text). */
export function size(n) {
  let value = Math.max(Number(n) || 0, 0);
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (value >= 999.5 && i < units.length - 1) {
    value /= 1000;
    i += 1;
  }
  return `${i < 2 || value >= 99.5 ? Math.round(value) : Math.round(value * 10) / 10} ${units[i]}`;
}

export function truncate(text, max) {
  const s = String(text ?? '');
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

/** localStorage that never throws (private mode, disabled storage, quota). */
export const storage = {
  get(key, fallback = null) {
    try {
      const raw = window.localStorage.getItem(key);
      return raw == null ? fallback : JSON.parse(raw);
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try {
      window.localStorage.setItem(key, JSON.stringify(value));
    } catch {
      /* storage unavailable: the preference just does not persist */
    }
  },
  /** Like set, but says whether the value really was stored (read back). */
  put(key, value) {
    try {
      window.localStorage.setItem(key, JSON.stringify(value));
      return window.localStorage.getItem(key) === JSON.stringify(value);
    } catch {
      return false;
    }
  },
  remove(key) {
    try {
      window.localStorage.removeItem(key);
    } catch {
      /* nothing stored, nothing to remove */
    }
  },
};

/**
 * Show a blob: URL (from api.js imageUrl) in an <img>, releasing the one it showed before.
 * Pass null to clear the image.
 */
export function setBlobImage(img, src) {
  const old = img.dataset.blob;
  if (src) {
    img.src = src;
    img.dataset.blob = src;
  } else {
    img.removeAttribute('src');
    delete img.dataset.blob;
  }
  if (old && old !== src) URL.revokeObjectURL(old);
}

export function debounce(fn, ms) {
  let timer = 0;
  return (...args) => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => fn(...args), ms);
  };
}

/** Read a File as text (UTF-8). */
export function readFileText(file) {
  if (typeof file.text === 'function') return file.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error || new Error('read failed'));
    reader.readAsText(file);
  });
}

/** Wire a drop zone: toggles .is-drag and hands dropped files to onFiles. */
export function dropZone(node, onFiles) {
  let depth = 0;
  const hasFiles = (e) => Array.from(e.dataTransfer?.types || []).includes('Files');
  node.addEventListener('dragenter', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth += 1;
    node.classList.add('is-drag');
  });
  node.addEventListener('dragover', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  });
  node.addEventListener('dragleave', () => {
    depth = Math.max(0, depth - 1);
    if (depth === 0) node.classList.remove('is-drag');
  });
  node.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth = 0;
    node.classList.remove('is-drag');
    const files = Array.from(e.dataTransfer.files || []);
    if (files.length) onFiles(files);
  });
}

export function initials(name) {
  const words = String(name || '?').trim().split(/\s+/).filter(Boolean);
  if (!words.length) return '?';
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}

export const PROGRAM_COLORS = ['cyan', 'orange', 'green', 'magenta', 'yellow', 'red'];

// The program badge (initials or picture) lives in avatars.js.

const STATUS_LABELS = {
  offline: 'OFFLINE',
  starting: 'STARTING',
  idle: 'IDLE',
  working: 'WORKING',
  waiting_user: 'WAITING FOR USER',
  waiting_approval: 'NEEDS APPROVAL',
  paused: 'PAUSED',
  error: 'ERROR',
};

export const statusLabel = (status) => STATUS_LABELS[status] || String(status || 'offline').toUpperCase();

const STATUS_CLASSES = new Set(Object.keys(STATUS_LABELS));
export const statusClass = (status) => `st-${STATUS_CLASSES.has(status) ? status : 'offline'}`;

/** Replace every st-* class on node with the one for status. */
export function setStatusClass(node, status) {
  for (const cls of Array.from(node.classList)) {
    if (cls.startsWith('st-')) node.classList.remove(cls);
  }
  node.classList.add(statusClass(status));
}

export function statusChip(status, detail = '') {
  const chip = h('span', { class: ['chip-status', statusClass(status)], title: detail || null },
    h('span', { class: 'dot' }),
    h('span', { class: 'chip-label', text: statusLabel(status) }));
  return chip;
}
