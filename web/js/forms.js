// Small form building blocks shared by the wizard, program settings and global settings.

import { api, listOf } from './api.js';
import { add, h, clear, PROGRAM_COLORS } from './dom.js';
import { state, getProvider } from './store.js';
import { modelOf } from './provider-presets.js';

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
    refresh() {
      fill(select.value ? Number(select.value) : value);
    },
  };
}

/**
 * Model text input with suggestions loaded from /api/providers/{id}/models.
 * setProvider(id) updates the placeholder (provider default) and the suggestion list.
 */
export function modelInput(value = '') {
  const listId = nextId('models');
  const datalist = h('datalist', { id: listId });
  const input = h('input', { type: 'text', value: value || '', list: listId, spellcheck: false, autocomplete: 'off', class: 'mono' });
  const node = h('span', { class: 'model-input' }, input, datalist);
  let token = 0;
  return {
    node,
    input,
    get value() {
      return input.value.trim() || null;
    },
    async setProvider(providerId) {
      const provider = providerId == null ? null : getProvider(providerId);
      input.placeholder = provider ? `Provider default (${modelOf(provider) || 'none chosen yet'})` : 'Provider default';
      clear(datalist);
      if (!provider) return;
      const mine = (token += 1);
      try {
        const res = await api.get(`/api/providers/${provider.id}/models`);
        if (mine !== token) return;
        for (const model of listOf(res, 'models').slice(0, 300)) add(datalist, h('option', { value: String(model) }));
      } catch {
        /* suggestions are optional */
      }
    },
  };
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
