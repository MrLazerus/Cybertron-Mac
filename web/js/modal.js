// Modal dialogs (native <dialog>: focus trap, Esc, backdrop) and toasts.

import { add, h, button, icon, busy } from './dom.js';
import { errorText } from './api.js';

let idSeq = 0;
const uid = (prefix) => `${prefix}-${++idSeq}`;

/**
 * Open a modal. options: title, cls, body (Node | Node[]), actions (Node[]), onClose(),
 * dismissable (Esc / backdrop / X close it; default true), guard() → false blocks dismissal,
 * label (accessible name when there is no visible title), describedBy (id(s) of the text that
 * explains a small dialog; leave it off large ones).
 * Returns {dialog, body, footer, close(), setTitle(text)}.
 */
export function openModal({ title = '', cls = '', body = null, actions = null, onClose = null, dismissable = true, guard = null, label = '', describedBy = '' } = {}) {
  const titleEl = h('h2', { class: 'modal-title', id: uid('modal-title'), text: title });
  const closeBtn = button('Close', { icon: 'close', iconOnly: true, cls: 'ghost' });
  const bodyEl = h('div', { class: 'modal-body' }, body);
  const footer = h('div', { class: 'modal-actions' }, actions);
  if (!actions || !actions.length) footer.hidden = true;
  const dialog = h('dialog', { class: ['modal', 'panel', cls], 'aria-describedby': describedBy || null },
    h('header', { class: 'modal-head' }, titleEl, dismissable ? closeBtn : null),
    bodyEl, footer);
  // A dialog takes no accessible name from its content: point it at the title, or fall back
  // to a label when the title is empty (aria-labelledby to an empty heading names nothing).
  const fallbackLabel = label || 'Dialog';
  function applyName() {
    if (titleEl.textContent.trim()) {
      dialog.setAttribute('aria-labelledby', titleEl.id);
      dialog.removeAttribute('aria-label');
    } else {
      dialog.removeAttribute('aria-labelledby');
      dialog.setAttribute('aria-label', fallbackLabel);
    }
  }
  applyName();
  let closed = false;

  function close() {
    if (closed) return;
    closed = true;
    if (dialog.open) dialog.close();
    // Toasts shown inside this dialog (see host()) must outlive it: move them to the next
    // open dialog, or back to the page. Done after dialog.close() so this dialog no longer
    // counts as open, and before onClose() so a toast raised there lands in a live container.
    const toasts = document.getElementById('toasts');
    if (toasts && dialog.contains(toasts)) add(toastParent(), toasts);
    dialog.remove();
    if (onClose) onClose();
  }
  function tryDismiss() {
    if (!dismissable) return;
    if (guard && guard() === false) return;
    close();
  }

  closeBtn.addEventListener('click', tryDismiss);
  dialog.addEventListener('cancel', (e) => {
    e.preventDefault();
    tryDismiss();
  });
  // Backdrop click: the event target is the dialog itself only outside its content box.
  let downOnBackdrop = false;
  dialog.addEventListener('mousedown', (e) => {
    downOnBackdrop = e.target === dialog;
  });
  dialog.addEventListener('click', (e) => {
    if (e.target === dialog && downOnBackdrop) tryDismiss();
  });

  add(document.body, dialog);
  dialog.showModal();
  // Toasts still on screen would sit under this dialog's backdrop: bring them along.
  const showing = document.getElementById('toasts');
  if (showing && showing.children.length && showing.parentNode !== dialog) add(dialog, showing);
  return {
    dialog,
    body: bodyEl,
    footer,
    close,
    setTitle(text) {
      titleEl.textContent = text;
      applyName();
    },
  };
}

/** Promise<boolean>. danger styles the confirm button red. careful: the first focus is on Cancel, as with danger. */
export function confirmDialog({ title, message, confirmLabel = 'Confirm', cancelLabel = 'Cancel', danger = false, careful = danger, detail = null }) {
  return new Promise((resolve) => {
    let answer = false;
    const ok = button(confirmLabel, { cls: danger ? 'danger solid' : 'primary' });
    const cancel = button(cancelLabel, { cls: 'ghost' });
    const text = h('p', { class: 'modal-text', id: uid('modal-text'), text: message });
    const more = detail ? h('p', { class: 'hint', id: uid('modal-detail'), text: detail }) : null;
    const modal = openModal({
      title,
      cls: danger ? 'modal-sm is-danger' : 'modal-sm',
      body: [text, more],
      describedBy: more ? `${text.id} ${more.id}` : text.id,
      actions: [cancel, ok],
      onClose: () => resolve(answer),
    });
    ok.addEventListener('click', () => {
      answer = true;
      modal.close();
    });
    cancel.addEventListener('click', () => modal.close());
    (careful ? cancel : ok).focus();
  });
}

/**
 * Promise<string|null>. validate(value) → error string or ''. match: the user must type this
 * exact text (used for destructive confirmations).
 */
export function promptDialog({ title, message = '', label = '', value = '', placeholder = '', confirmLabel = 'OK', validate = null, match = null, danger = false }) {
  return new Promise((resolve) => {
    let answer = null;
    const input = h('input', { type: 'text', value, placeholder, autocomplete: 'off', spellcheck: false, 'aria-label': label || title });
    const error = h('p', { class: 'field-error', role: 'alert' });
    const ok = button(confirmLabel, { cls: danger ? 'danger solid' : 'primary', type: 'submit' });
    const cancel = button('Cancel', { cls: 'ghost' });
    const text = message ? h('p', { class: 'modal-text', id: uid('modal-text'), text: message }) : null;
    const form = h('form', { class: 'stack' },
      text,
      label ? h('label', { class: 'field' }, h('span', { class: 'label', text: label }), input) : input,
      error);
    const modal = openModal({
      title,
      cls: danger ? 'modal-sm is-danger' : 'modal-sm',
      body: form,
      describedBy: text ? text.id : '',
      actions: [cancel, ok],
      onClose: () => resolve(answer),
    });
    const check = () => {
      const text = input.value.trim();
      if (match != null) return text === match ? '' : `Type "${match}" to confirm.`;
      if (!text) return 'Required.';
      return validate ? validate(text) || '' : '';
    };
    if (match != null) {
      ok.disabled = true;
      input.addEventListener('input', () => {
        ok.disabled = input.value.trim() !== match;
      });
    }
    const submit = (e) => {
      e.preventDefault();
      const problem = check();
      if (problem) {
        error.textContent = problem;
        input.focus();
        return;
      }
      answer = input.value.trim();
      modal.close();
    };
    form.addEventListener('submit', submit);
    ok.addEventListener('click', submit);
    cancel.addEventListener('click', () => modal.close());
    input.focus();
    input.select();
  });
}

// --- toasts -------------------------------------------------------------------------------

/** Where the toast container belongs: inside the top-most open modal, else the page. */
function toastParent() {
  const openDialogs = document.querySelectorAll('dialog[open]');
  return openDialogs.length ? openDialogs[openDialogs.length - 1] : document.body;
}

function host() {
  let node = document.getElementById('toasts');
  if (!node) {
    node = h('div', { id: 'toasts', class: 'toasts', role: 'status', 'aria-live': 'polite' });
    add(document.body, node);
  }
  // A modal <dialog> lives in the top layer and would cover the toasts; put them inside it.
  // openModal's close() moves the container back out before the dialog is removed.
  const top = toastParent();
  if (node.parentNode !== top) add(top, node);
  return node;
}

/** kind: info | ok | error. action: {label, onClick}. timeout 0 keeps it until dismissed. */
export function toast(message, { kind = 'info', action = null, timeout = null } = {}) {
  const node = h('div', { class: ['toast', `toast-${kind}`], role: kind === 'error' ? 'alert' : null },
    icon(kind === 'error' ? 'warn' : kind === 'ok' ? 'check' : 'bolt'),
    h('span', { class: 'toast-text', text: message }));
  let timer = 0;
  const dismiss = () => {
    window.clearTimeout(timer);
    node.remove();
  };
  if (action) {
    add(node, button(action.label, {
      cls: 'ghost small',
      onClick: () => {
        dismiss();
        action.onClick();
      },
    }));
  }
  add(node, button('Dismiss', { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: dismiss }));
  const container = host();
  add(container, node);
  while (container.children.length > 5) container.firstElementChild.remove();
  const ms = timeout ?? (kind === 'error' ? 9000 : 4500);
  if (ms > 0) timer = window.setTimeout(dismiss, ms);
  return dismiss;
}

export const toastError = (err, prefix = '') => toast(`${prefix}${prefix ? ': ' : ''}${errorText(err)}`, { kind: 'error' });

/** Run an action from a button with busy state; failures become error toasts. */
export async function act(btn, fn, { success = '', failure = '' } = {}) {
  try {
    const result = await busy(btn, fn);
    if (success) toast(success, { kind: 'ok' });
    return result;
  } catch (err) {
    if (err && err.name === 'AbortError') return undefined;
    toastError(err, failure);
    return undefined;
  }
}
