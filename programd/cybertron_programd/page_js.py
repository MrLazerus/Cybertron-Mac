"""JavaScript injected into pages through CDP (Runtime.evaluate / Runtime.callFunctionOn).

Kept as plain strings: no build step, no external files. Everything is written to be safe on
arbitrary pages: no globals are left behind except the data-cybertron-ref attributes."""

from __future__ import annotations

REF_ATTR = "data-cybertron-ref"

# Tags visible interactive elements with data-cybertron-ref="<n>" and returns a description of the page.
# Arguments are substituted with str.replace: __MAX_EL__, __MAX_TEXT__.
SNAPSHOT_JS = r"""
(() => {
  const MAX_EL = __MAX_EL__, MAX_TEXT = __MAX_TEXT__, ATTR = 'data-cybertron-ref';
  const ROLES = new Set(['button','link','checkbox','radio','tab','menuitem','menuitemcheckbox',
    'menuitemradio','option','switch','combobox','textbox','searchbox','slider','spinbutton',
    'treeitem','listbox']);
  const clean = (s, n) => {
    s = (s == null ? '' : String(s)).replace(/\s+/g, ' ').trim();
    return s.length > n ? s.slice(0, n - 1) + '…' : s;
  };
  const roots = [];          // documents and open shadow roots, top document first
  const crossFrames = [];
  const collectRoots = (root, depth) => {
    roots.push(root);
    if (depth > 5) return;
    let all;
    try { all = root.querySelectorAll('*'); } catch (e) { return; }
    let n = 0;
    for (const el of all) {
      if (++n > 40000) break;
      if (el.shadowRoot) collectRoots(el.shadowRoot, depth + 1);
      const tag = el.tagName;
      if (tag === 'IFRAME' || tag === 'FRAME') {
        let d = null;
        try { d = el.contentDocument; } catch (e) { d = null; }
        if (d && d.documentElement) collectRoots(d, depth + 1);
        else if (crossFrames.length < 5) {
          const r = el.getBoundingClientRect();
          if (r.width > 40 && r.height > 40) crossFrames.push(clean(el.src || el.name || 'iframe', 120));
        }
      }
    }
  };
  collectRoots(document, 0);
  for (const root of roots) {
    try { for (const el of root.querySelectorAll('[' + ATTR + ']')) el.removeAttribute(ATTR); } catch (e) {}
  }

  const frameOffset = (el) => {
    let x = 0, y = 0, win = el.ownerDocument.defaultView;
    try {
      while (win && win !== window && win.frameElement) {
        const fr = win.frameElement.getBoundingClientRect();
        x += fr.left + win.frameElement.clientLeft; y += fr.top + win.frameElement.clientTop;
        win = win.parent;
      }
    } catch (e) {}
    return [x, y];
  };
  const styleOf = (el) => {
    const win = el.ownerDocument.defaultView || window;
    try { return win.getComputedStyle(el); } catch (e) { return null; }
  };
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const cs = styleOf(el);
    if (cs && (cs.visibility === 'hidden' || cs.visibility === 'collapse' || cs.display === 'none')) return false;
    return true;
  };
  const roleOf = (el) => {
    const tag = el.tagName.toLowerCase();
    const r = (el.getAttribute('role') || '').trim().toLowerCase().split(/\s+/)[0];
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'hidden') return null;
      if (r && ROLES.has(r)) return r;
      if (t === 'checkbox' || t === 'radio') return t;
      if (t === 'submit' || t === 'button' || t === 'reset' || t === 'image') return 'button';
      if (t === 'range') return 'slider';
      if (t === 'file') return 'file-input';
      if (t === 'search') return 'searchbox';
      return 'textbox';
    }
    if (r && ROLES.has(r)) return r;
    if (tag === 'a' && el.hasAttribute('href')) return 'link';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'select') return el.multiple ? 'listbox' : 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (el.isContentEditable && !(el.parentElement && el.parentElement.isContentEditable)) return 'textbox';
    if (el.hasAttribute('onclick')) return 'clickable';
    const ti = el.getAttribute('tabindex');
    if (ti !== null && ti !== '-1' && !r && tag !== 'body' && tag !== 'html' && tag !== 'iframe') return 'clickable';
    return null;
  };
  const textOf = (el) => {
    let t = '';
    try { t = el.innerText; } catch (e) {}
    if (!t) t = el.textContent || '';
    return t;
  };
  const nameOf = (el) => {
    const doc = el.ownerDocument;
    let n = el.getAttribute('aria-label');
    if (!n) {
      const ids = el.getAttribute('aria-labelledby');
      if (ids) {
        n = ids.split(/\s+/).map((id) => {
          const root = el.getRootNode();
          const t = (root.getElementById ? root.getElementById(id) : null) || doc.getElementById(id);
          return t ? textOf(t) : '';
        }).join(' ');
      }
    }
    const tag = el.tagName.toLowerCase();
    if (!n && (tag === 'input' || tag === 'select' || tag === 'textarea')) {
      try { if (el.labels && el.labels.length) n = textOf(el.labels[0]); } catch (e) {}
      if (!n && tag === 'input') {
        const t = (el.type || '').toLowerCase();
        if (t === 'submit' || t === 'button' || t === 'reset') n = el.value || t;
        if (t === 'image') n = el.alt;
      }
      if (!n) n = el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || el.id;
    }
    if (!n && tag !== 'select' && tag !== 'textarea' && !el.isContentEditable) n = textOf(el);
    if (!n || !n.trim()) {
      const img = el.querySelector ? el.querySelector('img[alt], svg[aria-label], [title]') : null;
      n = el.getAttribute('title') || el.getAttribute('alt') ||
          (img ? (img.getAttribute('alt') || img.getAttribute('aria-label') || img.getAttribute('title')) : '') ||
          el.getAttribute('placeholder') || el.getAttribute('name') || '';
    }
    return clean(n, 100);
  };

  const vw = window.innerWidth, vh = window.innerHeight;
  const found = [];            // {el, role, inView, labelFor}
  const seen = new Set();
  const consider = (el, role, input) => {
    if (seen.has(el)) return;
    seen.add(el);
    const r = el.getBoundingClientRect();
    const off = frameOffset(el);
    const top = r.top + off[1], left = r.left + off[0];
    const inView = top < vh && top + r.height > 0 && left < vw && left + r.width > 0;
    found.push({ el, role, inView, input: input || el });
  };
  const SEL = 'a[href],button,input,select,textarea,summary,[role],[onclick],[contenteditable],[tabindex]';
  for (const root of roots) {
    let list;
    try { list = root.querySelectorAll(SEL); } catch (e) { continue; }
    for (const el of list) {
      const role = roleOf(el);
      if (!role) continue;
      if (isVisible(el)) { consider(el, role); continue; }
      // visually hidden checkbox/radio/file inputs are operated through their label
      if (el.tagName === 'INPUT' && (role === 'checkbox' || role === 'radio' || role === 'file-input')) {
        let lab = null;
        try { lab = el.labels && el.labels[0]; } catch (e) {}
        if (lab && isVisible(lab)) consider(lab, role, el);
      }
    }
  }
  // elements that only look clickable (cursor: pointer), e.g. divs with JS click listeners
  let checks = 0, extra = 0;
  for (const root of roots) {
    if (extra >= 60 || checks >= 6000) break;
    let list;
    try { list = root.querySelectorAll('div,span,li,img,svg,td,label,i,p,h1,h2,h3,h4'); } catch (e) { continue; }
    for (const el of list) {
      if (extra >= 60 || ++checks > 6000) break;
      if (seen.has(el)) continue;
      const cs = styleOf(el);
      if (!cs || cs.cursor !== 'pointer') continue;
      const parent = el.parentElement;
      if (parent) { const ps = styleOf(parent); if (ps && ps.cursor === 'pointer') continue; }
      if (!isVisible(el)) continue;
      let anc = el, inside = false;
      while (anc) { if (seen.has(anc)) { inside = true; break; } anc = anc.parentElement; }
      if (inside) continue;
      let holds = false;
      for (const f of found) { if (el.contains(f.el)) { holds = true; break; } }
      if (holds) continue;
      if (!nameOf(el)) continue;
      consider(el, 'clickable');
      extra++;
    }
  }

  let chosen = found;
  let omitted = 0;
  if (found.length > MAX_EL) {
    const keep = new Set();
    for (const f of found) { if (f.inView && keep.size < MAX_EL) keep.add(f); }
    for (const f of found) { if (keep.size >= MAX_EL) break; keep.add(f); }
    chosen = found.filter((f) => keep.has(f));
    omitted = found.length - chosen.length;
  }

  const elements = [];
  let ref = 0;
  for (const f of chosen) {
    const el = f.el, inp = f.input;
    ref += 1;
    try { el.setAttribute(ATTR, String(ref)); } catch (e) { continue; }
    const tag = inp.tagName.toLowerCase();
    const item = { ref, role: f.role, name: nameOf(inp) || (inp !== el ? clean(textOf(el), 100) : '') };
    const states = [];
    if (tag === 'input' || tag === 'textarea') {
      const t = (inp.type || 'text').toLowerCase();
      if (t === 'password') item.value = inp.value ? '•'.repeat(Math.min(inp.value.length, 12)) : '';
      else if (t !== 'checkbox' && t !== 'radio' && t !== 'submit' && t !== 'button' && t !== 'reset' &&
               t !== 'image' && t !== 'file') item.value = clean(inp.value, 80);
      if (tag === 'input' && !['text', 'checkbox', 'radio', 'submit', 'button', 'reset', 'image', 'search', 'file', 'range'].includes(t)) item.type = t;
      if (t === 'file' && inp.files && inp.files.length) item.value = clean(Array.from(inp.files).map((x) => x.name).join(', '), 80);
      if (inp.checked) states.push('checked');
      if (inp.required) states.push('required');
      if (inp.readOnly) states.push('readonly');
    } else if (tag === 'select') {
      const opts = Array.from(inp.options || []);
      item.value = clean(opts.filter((o) => o.selected).map((o) => o.text).join(', '), 80);
      item.options = opts.slice(0, 15).map((o) => clean(o.text, 40));
      if (opts.length > 15) item.options.push('… ' + (opts.length - 15) + ' more');
    } else if (inp.isContentEditable) {
      item.value = clean(textOf(inp), 80);
    } else if (tag === 'a') {
      const href = inp.getAttribute('href') || '';
      if (href && !href.startsWith('javascript:') && href !== '#') item.href = href.length > 90 ? href.slice(0, 89) + '…' : href;
      if (inp.target === '_blank') states.push('opens new tab');
    }
    if (inp.disabled || inp.getAttribute('aria-disabled') === 'true') states.push('disabled');
    const ac = inp.getAttribute('aria-checked');
    if (ac === 'true' && !states.includes('checked')) states.push('checked');
    if (inp.getAttribute('aria-selected') === 'true') states.push('selected');
    const ex = inp.getAttribute('aria-expanded');
    if (ex === 'true') states.push('expanded'); else if (ex === 'false') states.push('collapsed');
    if (inp.getAttribute('aria-pressed') === 'true') states.push('pressed');
    try { if (inp.ownerDocument.activeElement === inp) states.push('focused'); } catch (e) {}
    if (!f.inView) states.push('offscreen');
    if (states.length) item.states = states;
    elements.push(item);
  }

  // ---- visible text -------------------------------------------------------------------------
  let text = '', truncated = false, skippedAbove = false;
  const body = document.body;
  let full = '';
  try { full = body ? body.innerText : ''; } catch (e) { full = ''; }
  full = full.replace(/[ \t ]+/g, ' ').replace(/ ?\n ?/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  if (full.length <= MAX_TEXT) {
    text = full;
  } else if (window.scrollY < 50) {
    text = full.slice(0, MAX_TEXT); truncated = true;
  } else {
    // long page scrolled down: start at the first text that is at or below the viewport top
    const parts = [];
    let size = 0, walked = 0;
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    let node, lastBlock = null;
    while ((node = walker.nextNode())) {
      if (++walked > 30000) break;
      const v = node.nodeValue;
      if (!v || !v.trim()) continue;
      const p = node.parentElement;
      if (!p) continue;
      const tag = p.tagName;
      if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') continue;
      const r = p.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) continue;
      if (r.bottom < 0) { skippedAbove = true; continue; }
      const cs = styleOf(p);
      if (cs && (cs.visibility === 'hidden' || cs.display === 'none')) continue;
      const inline = cs && cs.display.startsWith('inline');
      const block = inline ? (p.closest('p,div,li,td,th,h1,h2,h3,h4,h5,h6,section,article,tr,pre,blockquote') || p) : p;
      const piece = v.replace(/\s+/g, ' ');
      parts.push((block !== lastBlock && parts.length ? '\n' : '') + piece);
      lastBlock = block;
      size += piece.length + 1;
      if (size >= MAX_TEXT) { truncated = true; break; }
    }
    text = parts.join('').replace(/ ?\n ?/g, '\n').trim();
    if (!text) { text = full.slice(0, MAX_TEXT); truncated = true; skippedAbove = false; }
  }
  // text of same-origin iframes, while budget remains
  for (const root of roots) {
    if (root === document || root.nodeType !== 9) continue;
    if (text.length >= MAX_TEXT) { truncated = true; break; }
    let t = '';
    try { t = root.body ? root.body.innerText : ''; } catch (e) {}
    t = (t || '').replace(/[ \t ]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
    if (!t) continue;
    const room = MAX_TEXT - text.length;
    if (t.length > room) { t = t.slice(0, room); truncated = true; }
    text += '\n--- iframe ---\n' + t;
  }

  const se = document.scrollingElement || document.documentElement;
  return {
    url: location.href, title: document.title, readyState: document.readyState,
    elements, omitted, text, truncated, skippedAbove, fullTextLength: full.length, crossFrames,
    scroll: { y: Math.round(window.scrollY), max: Math.max(0, Math.round((se ? se.scrollHeight : 0) - vh)), vh, vw },
  };
})()
"""

# Expression returning the element tagged with the given ref (searches shadow roots and
# same-origin iframes), or null. Use: FIND_JS.replace("__REF__", str(ref))
FIND_JS = r"""
(() => {
  const sel = '[data-cybertron-ref="__REF__"]';
  const search = (root, depth) => {
    let hit = null;
    try { hit = root.querySelector(sel); } catch (e) {}
    if (hit) return hit;
    if (depth > 5) return null;
    let all;
    try { all = root.querySelectorAll('*'); } catch (e) { return null; }
    let n = 0;
    for (const el of all) {
      if (++n > 40000) break;
      if (el.shadowRoot) { hit = search(el.shadowRoot, depth + 1); if (hit) return hit; }
      if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
        let d = null;
        try { d = el.contentDocument; } catch (e) {}
        if (d) { hit = search(d, depth + 1); if (hit) return hit; }
      }
    }
    return null;
  };
  return search(document, 0);
})()
"""

# callFunctionOn(element): centre of the element in top-level viewport coordinates (fallback
# when DOM.getContentQuads has nothing).
RECT_JS = r"""
function () {
  const r = this.getBoundingClientRect();
  let x = r.left + r.width / 2, y = r.top + r.height / 2;
  let win = this.ownerDocument.defaultView;
  try {
    while (win && win !== win.top && win.frameElement) {
      const fr = win.frameElement.getBoundingClientRect();
      x += fr.left + win.frameElement.clientLeft; y += fr.top + win.frameElement.clientTop;
      win = win.parent;
    }
  } catch (e) {}
  return { x, y, w: r.width, h: r.height };
}
"""

# callFunctionOn(element, x, y): does a click at (x, y) land on the element?
HIT_JS = r"""
function (x, y) {
  let doc;
  try { doc = window.top.document; } catch (e) { doc = document; }
  let hit = doc.elementFromPoint(x, y);
  for (let i = 0; i < 12 && hit; i++) {
    if (hit.shadowRoot) {
      const inner = hit.shadowRoot.elementFromPoint(x, y);
      if (inner && inner !== hit) { hit = inner; continue; }
    }
    if (hit.tagName === 'IFRAME' || hit.tagName === 'FRAME') {
      let d = null;
      try { d = hit.contentDocument; } catch (e) {}
      if (!d) break;
      const r = hit.getBoundingClientRect();
      x -= r.left + hit.clientLeft; y -= r.top + hit.clientTop;
      const inner = d.elementFromPoint(x, y);
      if (inner) { hit = inner; continue; }
    }
    break;
  }
  if (!hit) return { ok: false, hit: 'nothing' };
  const up = (n) => n.parentNode || n.host || null;
  let n = hit;
  while (n) { if (n === this) return { ok: true }; n = up(n); }
  n = this;
  while (n) { if (n === hit) return { ok: true }; n = up(n); }
  if (hit.tagName === 'LABEL' && hit.control === this) return { ok: true };
  if (this.tagName === 'LABEL' && this.control === hit) return { ok: true };
  const desc = hit.tagName.toLowerCase() + (hit.id ? '#' + hit.id : '') +
    (hit.className && typeof hit.className === 'string' ? '.' + hit.className.trim().split(/\s+/).slice(0, 2).join('.') : '');
  return { ok: false, hit: desc };
}
"""

# callFunctionOn(element): prepare for typing. Focuses and selects the current content.
# Returns {kind: 'text'|'select'|'file'|'set', ...} or {error}.
FOCUS_JS = r"""
function () {
  let el = this;
  if (el.tagName === 'LABEL' && el.control) el = el.control;
  const editable = (e) => {
    const t = e.tagName.toLowerCase();
    return t === 'input' || t === 'textarea' || t === 'select' || e.isContentEditable;
  };
  let warn = '';
  if (!editable(el)) {
    const inner = el.querySelector('input:not([type=hidden]),textarea,select,[contenteditable=""],[contenteditable="true"]');
    if (inner) el = inner; else warn = 'this element is not a text field; the text was typed with it focused';
  }
  const tag = el.tagName.toLowerCase();
  const type = tag === 'input' ? (el.type || 'text').toLowerCase() : tag;
  if (el.disabled) return { error: 'the element is disabled' };
  if (tag === 'select') return { kind: 'select' };
  if (tag === 'input') {
    if (['checkbox', 'radio', 'button', 'submit', 'reset', 'image'].includes(type))
      return { error: 'cannot type into a ' + type + ' input; use browser_click' };
    if (type === 'file') return { kind: 'file', multiple: !!el.multiple };
    if (['date', 'time', 'datetime-local', 'month', 'week', 'color', 'range'].includes(type))
      return { kind: 'set', type };
  }
  if (el.readOnly) return { error: 'the element is read-only' };
  try { el.scrollIntoView({ block: 'center', inline: 'nearest' }); } catch (e) {}
  try { el.focus({ preventScroll: true }); } catch (e) { try { el.focus(); } catch (e2) {} }
  let had = false;
  if (tag === 'input' || tag === 'textarea') {
    had = el.value.length > 0;
    try { el.select(); } catch (e) {}
  } else if (el.isContentEditable) {
    had = (el.textContent || '').length > 0;
    const d = el.ownerDocument, sel = d.defaultView.getSelection(), range = d.createRange();
    range.selectNodeContents(el);
    sel.removeAllRanges(); sel.addRange(range);
  }
  return { kind: 'text', had, warn, inner: el !== this };
}
"""

# callFunctionOn(element, value): set the value of date/time/color/range inputs natively.
SET_VALUE_JS = r"""
function (value) {
  let el = this;
  if (el.tagName === 'LABEL' && el.control) el = el.control;
  const desc = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value');
  if (desc && desc.set) desc.set.call(el, value); else el.value = value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { value: el.value };
}
"""

# callFunctionOn(select, wanted): choose an option by value or label.
SELECT_JS = r"""
function (wanted) {
  let el = this;
  if (el.tagName !== 'SELECT') el = el.querySelector('select') || el;
  const opts = Array.from(el.options || []);
  const w = String(wanted).trim(), lc = w.toLowerCase();
  const o = opts.find((x) => x.value === wanted) || opts.find((x) => x.text.trim() === w) ||
            opts.find((x) => x.text.trim().toLowerCase() === lc) ||
            opts.find((x) => lc && x.text.toLowerCase().includes(lc));
  if (!o) return { error: 'no option matches', options: opts.slice(0, 40).map((x) => x.text.trim()) };
  if (o.disabled) return { error: 'that option is disabled' };
  if (el.multiple) o.selected = true; else el.value = o.value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { selected: o.text.trim() };
}
"""

# Expression: does the page (or a same-origin iframe) show the text? __TEXT__ is a JSON string.
HAS_TEXT_JS = r"""
(() => {
  const want = __TEXT__.toLowerCase();
  const has = (doc, depth) => {
    let t = '';
    try { t = doc.body ? doc.body.innerText : ''; } catch (e) {}
    if (t && t.toLowerCase().includes(want)) return true;
    if (depth > 3) return false;
    let frames = [];
    try { frames = doc.querySelectorAll('iframe,frame'); } catch (e) {}
    for (const f of frames) {
      let d = null;
      try { d = f.contentDocument; } catch (e) {}
      if (d && has(d, depth + 1)) return true;
    }
    return false;
  };
  return has(document, 0);
})()
"""
