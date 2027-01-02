// Shared by the admin tabs (SPEC section 13): a switch with its information button, and page blocks.

import { add, h, button, icon, replace } from '../dom.js';
import { confirmDialog, toastError } from '../modal.js';
import { nextId } from '../forms.js';
import { errorText } from '../api.js';

/**
 * The small "i" button next to a switch. It opens the description below `host` (a click, a tap, Enter or
 * Space), and the same again or Esc closes it. text: a string or a list of paragraphs that say what the
 * switch does, what it changes, and how to undo it. Returns {button, panel}; put the panel after the row.
 */
export function infoButton(label, text) {
  const panel = h('div', { class: 'admin-info-panel', id: nextId('info'), role: 'note', hidden: true },
    (Array.isArray(text) ? text : [text]).map((line) => h('p', { text: line })));
  const btn = h('button', { type: 'button', class: 'admin-info-btn', 'aria-label': `About: ${label}`, 'aria-expanded': 'false', 'aria-controls': panel.id },
    h('span', { class: 'info-mark', 'aria-hidden': 'true', text: 'i' }));
  const show = (open) => {
    panel.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
  };
  btn.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    show(panel.hidden);
  });
  const esc = (e) => {
    if (e.key !== 'Escape' || panel.hidden) return;
    e.preventDefault(); // otherwise the dialog around it closes
    e.stopPropagation();
    show(false);
    btn.focus();
  };
  btn.addEventListener('keydown', esc);
  panel.addEventListener('keydown', esc);
  return { button: btn, panel };
}

/**
 * A switch with a title, a hint and an information button. save(on) → Promise stores it; when it fails the
 * switch goes back. confirm: {title, message, detail?, confirmLabel?}, or a function that returns it: the plain
 * dialog before switching ON. Switching off never asks. Returns {node, value, set(on), setDisabled(flag)}.
 */
export function toggle({ title, hint = '', info, value = false, confirm = null, save, warn = false }) {
  const about = infoButton(title, info);
  const input = h('input', { type: 'checkbox', role: 'switch', checked: Boolean(value), id: nextId('switch') });
  const hintEl = h('p', { class: 'hint', id: nextId('switch-hint'), text: hint });
  input.setAttribute('aria-describedby', hintEl.id);
  let current = Boolean(value);
  let busyNow = false;
  input.addEventListener('change', async () => {
    const wanted = input.checked;
    if (busyNow) {
      input.checked = current;
      return;
    }
    busyNow = true;
    input.checked = current; // shows what is stored, until the new value is stored
    try {
      const ask = wanted ? (typeof confirm === 'function' ? confirm() : confirm) : null;
      if (ask && !(await confirmDialog({ confirmLabel: 'Turn on', ...ask }))) return;
      input.checked = wanted;
      await save(wanted);
      current = wanted;
    } catch (err) {
      toastError(err);
    } finally {
      input.checked = current;
      busyNow = false;
      if (input.isConnected) input.focus();
    }
  });
  const node = h('div', { class: 'admin-toggle' },
    h('div', { class: 'admin-toggle-row' },
      h('span', { class: ['switch', warn ? 'switch-warn' : ''] }, input, h('span', { class: 'switch-track' })),
      h('div', { class: 'admin-toggle-text' },
        h('span', { class: 'admin-toggle-title' }, h('label', { class: 'toggle-title', for: input.id, text: title }), about.button),
        hintEl)),
    about.panel);
  return {
    node,
    get value() {
      return current;
    },
    set(on) {
      current = Boolean(on);
      if (!busyNow) input.checked = current;
    },
    setDisabled(flag) {
      input.disabled = Boolean(flag);
    },
  };
}

/**
 * Draws a list again and keeps what the user has there: the focus, what is folded open, and open descriptions.
 * The rows carry data-key. Without it a live update would take the focus away from a keyboard user.
 */
export function keepPlace(root, draw) {
  const nameOf = (node) => `${node.closest('[data-key]')?.getAttribute('data-key') || ''}|${node.tagName}|${node.type || ''}|${node.getAttribute('aria-label') || node.title || (node.tagName === 'SELECT' ? '' : node.textContent)}`;
  const now = document.activeElement;
  const focused = now && now !== root && root.contains(now) ? nameOf(now) : '';
  const opened = new Set(Array.from(root.querySelectorAll('details')).filter((d) => d.open).map((d) => nameOf(d.querySelector('summary'))));
  const told = new Set(Array.from(root.querySelectorAll('.admin-info-btn')).filter((b) => b.getAttribute('aria-expanded') === 'true').map(nameOf));
  draw();
  for (const item of root.querySelectorAll('details')) if (opened.has(nameOf(item.querySelector('summary')))) item.open = true;
  for (const btn of root.querySelectorAll('.admin-info-btn')) if (told.has(nameOf(btn))) btn.click();
  if (focused) Array.from(root.querySelectorAll('button, input, select, textarea, summary')).find((n) => nameOf(n) === focused)?.focus({ preventScroll: true });
}

/** The scrolling page of an admin tab: a title, one sentence, and cards below it. */
export function page(title, intro, ...cards) {
  return h('div', { class: 'admin-page scroll-view' },
    h('header', { class: 'admin-head' }, h('h2', { text: title }), intro ? h('p', { class: 'hint', text: intro }) : null), cards);
}

/** load() → Promise; draw(data) → nodes. Shows "Reading…", and an error with a button to try again. */
export function loaded(slot, load, draw, isAlive = () => true) {
  const run = async () => {
    replace(slot, h('p', { class: 'hint', role: 'status', text: 'Reading…' }));
    try {
      const data = await load();
      if (isAlive()) replace(slot, draw(data));
    } catch (err) {
      if (!isAlive()) return;
      replace(slot, h('div', { class: 'callout callout-warn' }, icon('warn'),
        h('div', null, h('p', { text: errorText(err) }), button('Try again', { cls: 'small', onClick: run }))));
    }
  };
  return run();
}

/** An empty list, said in words. */
export const empty = (text) => h('p', { class: 'empty admin-empty', text });

/** A result line for a Test button. kind: ok | warn | error. */
export function resultLine(kind, title, detail = '') {
  return h('div', { class: ['test-result', `is-${kind}`], role: 'status' }, icon(kind === 'ok' ? 'check' : 'warn'),
    h('div', null, h('p', { class: 'test-title', text: title }), detail ? h('p', { class: 'test-detail', text: detail }) : null));
}

export { add };
