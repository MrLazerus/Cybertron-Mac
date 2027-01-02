// What the pages of the Teams view share: the info icon, switches, lists that are patched in place, the dialog
// that shows what a change does before it is saved, and the cards for what waits for a confirmation.

import { api, errorText } from '../api.js';
import { h, button, icon, replace, busy, clockTime, fullTime } from '../dom.js';
import { nextId } from '../forms.js';
import { openModal, toast, toastError } from '../modal.js';
import { differenceRows, kindLabel, passKey, passOf, passSentence, previewSections } from '../teams-model.js';

/** An info icon that shows or hides an explanation: {btn, text}. Put text right after the line with btn. */
export function infoIcon(about, explanation) {
  const text = h('p', { class: 'info-text', id: nextId('info'), text: explanation, hidden: true });
  const btn = h('button', {
    type: 'button', class: 'info-btn', 'aria-label': `About: ${about}`, 'aria-expanded': 'false', 'aria-controls': text.id, title: `About: ${about}`,
  }, icon('info'));
  btn.addEventListener('click', () => {
    text.hidden = !text.hidden;
    btn.setAttribute('aria-expanded', String(!text.hidden));
  });
  return { btn, text };
}

/** A heading, label or button with an info icon behind it. */
export function withInfo(node, about, explanation) {
  const info = infoIcon(about, explanation);
  return h('div', { class: 'info-block' }, h('div', { class: 'info-line' }, node, info.btn), info.text);
}

/** A switch (with box: a tick box) with title, hint and info icon. input: a checkbox made by the caller. */
export function switchRow(input, { title, hint = '', info, box = false, warn = false }) {
  const about = infoIcon(title, info);
  const label = h('label', { class: 'toggle-row' },
    box ? input : h('span', { class: ['switch', warn ? 'switch-warn' : ''] }, input, h('span', { class: 'switch-track' })),
    h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: title }), hint ? h('span', { class: 'hint', text: hint }) : null));
  return h('div', { class: 'info-block' }, h('div', { class: 'info-line' }, label, about.btn), about.text);
}

/**
 * Make the children of list match items without rebuilding what stays: make(item) → {node, patch(item)}. Keeps
 * focus, open details and half-typed text. entries: a Map that the caller keeps between calls. list must have
 * no other children.
 */
export function patchList(list, entries, items, keyOf, make) {
  const wanted = new Set(items.map(keyOf));
  for (const [key, entry] of entries) {
    if (wanted.has(key)) continue;
    entry.node.remove();
    entries.delete(key);
  }
  let at = list.firstElementChild;
  for (const item of items) {
    const key = keyOf(item);
    let entry = entries.get(key);
    if (!entry) {
      entry = make(item);
      entries.set(key, entry);
    }
    entry.patch(item);
    if (entry.node === at) at = at.nextElementSibling;
    else list.insertBefore(entry.node, at);
  }
}

/** Set text only when it differs, so that a screen reader and a selection are left alone. */
export function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

export const emptyNote = (text) => h('p', { class: 'hint team-empty', text });

/** A titled part of a page. action: a button beside the title. */
export function section(title, { hint = '', action = null, cls = '' } = {}, ...kids) {
  const id = nextId('team-part');
  return h('section', { class: ['team-part', cls], 'aria-labelledby': id },
    h('div', { class: 'form-head' }, h('h2', { id, text: title }), action), hint ? h('p', { class: 'hint', text: hint }) : null, kids);
}

/** Another program's text: plain, under a line with the sender's name, which comes from the server. */
export function quotedText(from, text, { subject = '', at = '' } = {}) {
  return h('div', { class: 'team-quote' },
    h('p', { class: 'team-quote-from' }, h('span', { text: from }), at ? h('time', { class: 'muted small', text: clockTime(at), title: fullTime(at) }) : null),
    subject ? h('p', { class: 'team-quote-subject', text: subject }) : null,
    text ? h('p', { class: 'team-quote-text', text, tabIndex: 0 }) : null);
}

const KIND_CLASSES = { note: 'team-kind-note', question: 'team-kind-question', task: 'team-kind-task', reply: 'team-kind-reply' };
export const kindBadge = (kind) => h('span', { class: ['badge', KIND_CLASSES[kind] || 'team-kind-outcome'], text: kindLabel(kind) });

/** Tick boxes for passes, never ticked beforehand. ticked: a Set of pass keys that outlives a new preview. */
export function passBoxes(passes, ticked) {
  return h('ul', { class: 'team-passes' }, passes.map((p) => {
    const input = h('input', { type: 'checkbox', checked: ticked.has(passKey(p)) });
    input.addEventListener('change', () => {
      if (input.checked) ticked.add(passKey(p));
      else ticked.delete(passKey(p));
    });
    return h('li', null, switchRow(input, {
      box: true,
      title: `Let ${p.carrier_name} go on passing text between ${p.names[0]} and ${p.names[1]}`,
      hint: `${passSentence(p)}. Without this, it is stopped.`,
      info: `A pass lets ${p.carrier_name} use what it has read from one of the two in a message to the other. The two still cannot write to each other directly. You can take the pass back under "Who can talk".`,
    }));
  }));
}

const MAX_LINES = 40;

function renderPreview(box, result, ctx, ticked) {
  const parts = previewSections(result, ctx.programName);
  const passes = result.passes_needed || [];
  replace(box,
    result.problem ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('div', null, h('p', { text: result.problem }))) : null,
    parts.map((part) => h('div', { class: ['team-effect', `is-${part.id}`] },
      h('h3', { text: part.title }),
      h('ul', null, part.lines.slice(0, MAX_LINES).map((text) => h('li', { text })),
        part.lines.length > MAX_LINES ? h('li', { class: 'muted', text: `and ${part.lines.length - MAX_LINES} more` }) : null))),
    passes.length ? h('div', { class: 'team-effect' }, h('h3', { text: 'Programs that would be stopped' }), passBoxes(passes, ticked)) : null,
    !parts.length && !passes.length ? h('p', { class: 'hint', text: 'This changes nobody\'s links.' }) : null,
    parts.length && !result.enabled ? h('p', { class: 'hint', text: 'Messages are switched off, so nothing is sent until you switch them on.' }) : null);
}

/**
 * The dialog for everything that changes who can talk to whom. It shows what the change does, as the server works
 * it out, and saves exactly that. options: title, body (Node: a form), changes() → list of changes, or null while
 * the form is not complete, blocked() → why it cannot be done as things are, or '', confirmLabel, danger, note (a
 * sentence that always shows), onSaved(result), onClose().
 * Returns {refresh(), close(), dialog}: call refresh() whenever the form has changed.
 */
export function changeDialog(ctx, {
  title, body = null, changes, blocked = () => '', confirmLabel = 'Save', danger = false, note = '', onSaved = null, onClose = null,
}) {
  const ticked = new Set();
  const effects = h('div', { class: 'team-effects', role: 'status' });
  const problem = h('p', { class: 'field-error', role: 'alert' });
  const ok = button(confirmLabel, { cls: danger ? 'danger solid' : 'primary', disabled: true });
  const cancel = button('Cancel', { cls: 'ghost' });
  let shown = null; // {key, result}: the preview on screen
  let asked = 0;
  let open = true;
  const modal = openModal({
    title,
    cls: danger ? 'is-danger' : '',
    body: [body, note ? h('p', { class: 'modal-text', text: note }) : null, effects, problem],
    actions: [cancel, ok],
    onClose: () => {
      open = false;
      if (onClose) onClose();
    },
  });

  const codeOf = (err) => (err && err.data && err.data.code) || '';

  async function refresh(said = '') {
    const reason = blocked();
    const list = reason ? null : changes();
    asked += 1;
    const mine = asked;
    ok.disabled = true;
    shown = null;
    problem.textContent = reason || said;
    if (!list || !list.length) {
      replace(effects);
      return;
    }
    try {
      let result;
      try {
        result = await ctx.change(list, { dryRun: true });
      } catch (err) {
        if (codeOf(err) !== 'stale_revision') throw err;
        await ctx.reload();
        result = await ctx.change(list, { dryRun: true });
      }
      if (!open || mine !== asked) return;
      shown = { key: JSON.stringify(list), result };
      renderPreview(effects, result, ctx, ticked);
      ok.disabled = false;
    } catch (err) {
      if (!open || mine !== asked) return;
      replace(effects);
      problem.textContent = errorText(err);
    }
  }

  async function save() {
    const list = changes();
    if (!shown || JSON.stringify(list) !== shown.key) {
      await refresh();
      return;
    }
    const passes = (shown.result.passes_needed || []).filter((p) => ticked.has(passKey(p))).map((p) => ({ op: 'pass.give', ...passOf(p) }));
    try {
      const result = await ctx.change([...list, ...passes], { revision: shown.result.revision });
      if (result.passes_left_out) {
        toast('The link is cut. The passes were left out, because something changed meanwhile. You can give them under "Who can talk".', { timeout: 9000 });
      }
      await ctx.reload().catch(() => {});
      modal.close();
      if (onSaved) onSaved(result);
    } catch (err) {
      if (['stale_revision', 'reach_changed'].includes(codeOf(err))) {
        await ctx.reload().catch(() => {});
        await refresh(`${errorText(err)} Below is what it would do now.`);
      } else {
        problem.textContent = errorText(err);
      }
    }
  }

  ok.addEventListener('click', async () => {
    await busy(ok, save);
    if (open) ok.disabled = !shown;
  });
  cancel.addEventListener('click', () => modal.close());
  refresh();
  return { refresh: () => refresh(), close: modal.close, dialog: modal.dialog };
}

/** Save without a preview, for what changes nobody's links. The result, or null after an error message. */
export async function saveChange(ctx, list, failure = 'Not saved') {
  try {
    const result = await ctx.change(list);
    await ctx.reload().catch(() => {});
    return result;
  } catch (err) {
    toastError(err, failure);
    if (err.data && err.data.code === 'stale_revision') ctx.reload().catch(() => {});
    return null;
  }
}

/**
 * A link that waits for the user, or a pass that is missing (an item of confirmations.open): {node, patch(item)}
 * for patchList. Rebuilt only when its facts change; what is ticked stays ticked. settled(): where the focus goes
 * when the card is gone.
 */
export function confirmationCard(ctx, first, settled) {
  const ticked = new Set();
  const node = h('li', { class: 'card team-card' });
  let drawn = '';
  function patch(item) {
    const key = JSON.stringify(item);
    if (key === drawn) return;
    drawn = key;
    const isPass = item.type === 'pass';
    const ok = button(isPass ? 'Give the pass' : 'Confirm the link', { icon: 'check', cls: 'small' });
    ok.addEventListener('click', async () => {
      const passes = isPass ? [item] : (item.passes_needed || []).filter((p) => ticked.has(passKey(p)));
      try {
        await busy(ok, () => api.post('/api/teams/reach', {
          pairs: isPass ? [] : [{ program_ids: item.program_ids, fingerprint: item.fingerprint }], passes: passes.map(passOf),
        }));
        toast(isPass ? 'The pass is given.' : `The link between ${item.names[0]} and ${item.names[1]} is confirmed.`, { kind: 'ok' });
      } catch (err) {
        toastError(err);
      }
      const next = node.nextElementSibling || node.previousElementSibling;
      await ctx.reload().catch(() => {});
      if (!node.isConnected) ((next?.isConnected && next.querySelector('.team-card-actions button')) || settled()).focus();
    });
    if (isPass) {
      replace(node, h('h3', { text: `${item.carrier_name}: pass between ${item.names[0]} and ${item.names[1]}` }),
        h('p', { text: `${passSentence(item)}. This is stopped until you give it a pass.` }), h('div', { class: 'team-card-actions' }, ok));
      return;
    }
    const rows = differenceRows(item);
    replace(node,
      h('h3', { text: `${item.names[0]} and ${item.names[1]}` }),
      item.lapsed ? h('p', { class: 'team-warn', text: 'This link was open and has closed, because a setting changed.' }) : null,
      (item.provider_changed || []).length ? h('p', { text: 'The model provider has changed since you allowed this link, so the messages would go somewhere else.' }) : null,
      rows.length ? h('p', { text: 'These two can get at different things. A message from the one can lead the other to use what it can reach.' }) : null,
      rows.length ? h('div', { class: 'team-table-wrap' }, h('table', { class: 'team-table' },
        h('thead', null, h('tr', null, h('th', { text: 'Access', scope: 'col' }), item.names.map((n) => h('th', { text: n, scope: 'col' })))),
        h('tbody', null, rows.map((r) => h('tr', null, h('th', { text: r.label, scope: 'row' }), r.values.map((v) => h('td', { text: v }))))))) : null,
      (item.passes_needed || []).length ? passBoxes(item.passes_needed, ticked) : null,
      h('div', { class: 'team-card-actions' }, ok));
  }
  patch(first);
  return { node, patch };
}

/** The key of an item of confirmations.open, for patchList. */
export const confirmationKey = (item) => `${item.type}-${item.type === 'pass' ? passKey(item) : item.program_ids.join('-')}`;
