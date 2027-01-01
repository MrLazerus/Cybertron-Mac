// Small form building blocks shared by the wizard, program settings and global settings.

import { api, listOf } from './api.js';
import { add, h, button, icon, clear, replace, busy, PROGRAM_COLORS } from './dom.js';
import { state, getProvider } from './store.js';
import { confirmDialog, toast } from './modal.js';
import { modelOf } from './provider-presets.js';
import { createModelChoice } from './model-choice.js';

let uid = 0;
export const nextId = (prefix = 'f') => `${prefix}-${(uid += 1)}`;

/** Label + control + optional hint, wired with for/id and aria-describedby. */
export function field(label, control, { hint = '', cls = '' } = {}) {
  if (!control.id) control.id = nextId('field');
  const node = h('div', { class: ['field', cls] }, h('label', { class: 'label', for: control.id, text: label }), control);
  if (hint) {
    const hintEl = h('p', { class: 'hint', id: `${control.id}-hint`, text: hint });
    control.setAttribute('aria-describedby', hintEl.id);
    add(node, hintEl);
  }
  return node;
}

/**
 * Segmented control (radio group semantics). options: [[value, label, title?]].
 * Returns {node, get value, set value}.
 */
export function segmented(label, options, value, onChange = null) {
  const name = nextId('seg');
  let current = value;
  const node = h('div', { class: 'seg', role: 'radiogroup', 'aria-label': label });
  const inputs = options.map(([val, text, title]) => {
    const input = h('input', { type: 'radio', name, value: val, checked: val === current, class: 'sr-only' });
    input.addEventListener('change', () => {
      if (!input.checked) return;
      current = val;
      refresh();
      if (onChange) onChange(val);
    });
    const item = h('label', { class: 'seg-item', title: title || null }, input, h('span', { text }));
    add(node, item);
    return [val, input, item];
  });
  function refresh() {
    for (const [val, input, item] of inputs) {
      input.checked = val === current;
      item.classList.toggle('is-on', val === current);
    }
  }
  refresh();
  return {
    node,
    get value() {
      return current;
    },
    set value(next) {
      current = next;
      refresh();
    },
  };
}

/** Colour swatches for a program. Returns {node, get value, set value}. */
export function colorPicker(value = 'cyan', onChange = null) {
  const seg = segmented('Colour', PROGRAM_COLORS.map((c) => [c, c, c]), PROGRAM_COLORS.includes(value) ? value : 'cyan', onChange);
  seg.node.classList.add('swatches');
  Array.from(seg.node.children).forEach((item, index) => item.classList.add(`c-${PROGRAM_COLORS[index]}`, 'swatch'));
  return seg;
}

/** <select> of providers; keeps itself current. includeNone adds an empty choice. */
export function providerSelect(value = null) {
  const select = h('select', { class: 'provider-select' });
  function fill(selected) {
    clear(select);
    if (!state.providers.length) {
      add(select, h('option', { value: '', text: 'No providers configured' }));
      select.disabled = true;
      return;
    }
    select.disabled = false;
    for (const p of state.providers) {
      add(select, h('option', { value: String(p.id), text: `${p.name}${p.is_default ? ' (default)' : ''} — ${modelOf(p) || 'no model'}` }));
    }
    const wanted = selected != null && getProvider(selected) ? selected : (state.providers.find((p) => p.is_default) || state.providers[0]).id;
    select.value = String(wanted);
  }
  fill(value);
  return {
    node: select,
    get value() {
      return select.value ? Number(select.value) : null;
    },
    set value(next) {
      fill(next);
    },
    refresh() {
      fill(select.value ? Number(select.value) : value);
    },
  };
}

/**
 * "Model override" as a labelled field: a list with the provider's model first, the models the
 * provider offers and "Other…", which opens a text box. Without a list only the text box is there.
 * A name the provider does not list gets a warning. onChange() runs on the user's edits only.
 */
export function modelField(value = '', { onChange = () => {} } = {}) {
  const choice = createModelChoice({
    value,
    getProvider,
    loadModels: async (id) => listOf(await api.get(`/api/providers/${id}/models`), 'models'),
    onRender: render,
  });
  const select = h('select', { class: 'mono', id: nextId('model') });
  const input = h('input', { type: 'text', value: value || '', spellcheck: false, autocomplete: 'off', class: 'mono', id: nextId('model-name') });
  const label = h('label', { class: 'label', text: 'Model override' });
  const hint = h('p', { class: 'hint', id: nextId('model-hint') });
  const warning = h('div', { class: 'model-warning', id: nextId('model-warning'), role: 'status' });
  const node = h('div', { class: 'field model-input' }, label, select, input, hint, warning);
  for (const control of [select, input]) control.setAttribute('aria-describedby', `${hint.id} ${warning.id}`);
  let drawn = '';
  let warned = '';
  let typing = 0; // timer: the warning waits until the user stops typing

  function render() {
    const view = choice.view();
    const hadFocus = document.activeElement === select;
    // The list and the box are patched, never rebuilt while they stay the same: an answer or a
    // refresh must not disturb what the user is doing in them.
    const options = JSON.stringify(view.options);
    if (options !== drawn) {
      drawn = options;
      replace(select, view.options.map(([val, text]) => h('option', { value: val, text })));
    }
    select.value = view.selected;
    select.hidden = !view.list;
    input.hidden = !view.text;
    input.placeholder = view.list ? 'Model name' : view.placeholder;
    if (input.value.trim() !== (choice.value || '')) input.value = choice.value || '';
    if (view.list) input.setAttribute('aria-label', 'Name of the other model');
    else input.removeAttribute('aria-label');
    label.htmlFor = view.list ? select.id : input.id;
    hint.textContent = view.hint;
    if (hadFocus && select.hidden) input.focus();
    const text = typing ? '' : view.warning;
    const key = text && `${text}\n${view.inherit}`;
    if (key === warned) return;
    warned = key;
    replace(warning, text ? h('div', { class: 'callout callout-warn' }, icon('warn'),
      h('div', null, h('p', { text }), button(view.inherit, { cls: 'small', onClick: useProviderModel }))) : null);
  }
  function edited(change) {
    const before = choice.value;
    change();
    render();
    if (choice.value !== before) onChange();
  }
  function useProviderModel() {
    edited(() => choice.pick(''));
    (select.hidden ? input : select).focus();
  }
  select.addEventListener('change', () => edited(() => choice.pick(select.value)));
  input.addEventListener('input', () => {
    window.clearTimeout(typing);
    typing = window.setTimeout(() => {
      typing = 0;
      render();
    }, 600);
    edited(() => choice.type(input.value));
  });
  render();

  return {
    node,
    get value() {
      return choice.value;
    },
    setProvider: (id) => choice.setProvider(id),
    store(providerId, name) {
      choice.store(providerId, name);
      render();
    },
    focus() {
      (input.hidden ? select : input).focus();
    },
    /**
     * Before saving: Promise<boolean>. Asks once about a name the provider does not list; waits a
     * moment for a list that is still on its way. btn shows the wait. No question when the form
     * was left meanwhile (isOpen() is false): the answer is then false.
     */
    async confirm(btn, isOpen = () => true) {
      if (choice.value) await busy(btn, () => choice.settled(5000));
      if (!isOpen()) return false;
      if (!choice.needsConfirm()) return true;
      const yes = await confirmDialog({
        title: 'Model not in the list',
        message: choice.view().warning,
        detail: 'Some gateways accept names they do not list. Use it anyway?',
        confirmLabel: 'Use it anyway',
        cancelLabel: 'Go back',
      });
      if (yes) choice.accept();
      return yes;
    },
  };
}

/** A command to run elsewhere, with a copy button. */
export function commandLine(command) {
  const code = h('code', { class: 'command-text', text: command });
  const copy = button('Copy', { icon: 'clipboard', cls: 'small', title: 'Copy the command', onClick: async () => {
    try {
      await navigator.clipboard.writeText(command);
      toast('Command copied.', { kind: 'ok' });
    } catch {
      // No clipboard access (plain http from another machine, or not permitted): select it instead.
      window.getSelection().selectAllChildren(code);
      toast('Could not copy. The command is selected: press Ctrl+C (Cmd+C on a Mac).');
    }
  } });
  return h('div', { class: 'command-line' }, code, copy);
}

/** Parse a JSON object from a textarea; '' → {}. Throws Error with a readable message. */
export function parseJsonObject(text, label) {
  const trimmed = String(text || '').trim();
  if (!trimmed) return {};
  let value;
  try {
    value = JSON.parse(trimmed);
  } catch (err) {
    throw new Error(`${label}: not valid JSON (${err.message})`);
  }
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error(`${label}: must be a JSON object like {"key": "value"}`);
  return value;
}
