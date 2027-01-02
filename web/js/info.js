// A switch with an ⓘ button that explains it. The explanation is an ordinary part of the page that is shown and
// hidden ("disclosure"), not a bubble: it works with keyboard, screen reader and tap, and nothing can cut it off.

import { h, icon } from './dom.js';
import { nextId } from './forms.js';

const PARTS = [['does', 'What it does'], ['changes', 'What it changes'], ['undo', 'How to undo it']];

/** info: {name, does, changes, undo}; parts: [key, label] of each, if others fit better. Returns {button, panel, update(info)}. */
export function infoButton(info, parts = PARTS) {
  const values = parts.map(([key, term]) => [key, term, h('dd')]);
  const panel = h('dl', { class: 'info-panel', id: nextId('info'), hidden: true }, values.map(([, term, dd]) => [h('dt', { text: term }), dd]));
  const btn = h('button', { type: 'button', class: 'info-btn', 'aria-expanded': 'false', 'aria-controls': panel.id }, icon('info'));
  btn.addEventListener('click', () => {
    panel.hidden = !panel.hidden;
    btn.setAttribute('aria-expanded', String(!panel.hidden));
  });
  function update(next) {
    btn.setAttribute('aria-label', `About: ${next.name}`);
    for (const [key, , dd] of values) {
      if (dd.textContent !== next[key]) dd.textContent = next[key];
    }
  }
  update(info);
  return { button: btn, panel, update };
}

/**
 * A switch with its ⓘ. save(on) → Promise<boolean>: true when it is so now. Otherwise the switch goes back.
 * Returns {node, input, panel, update(info), set(on)}; set() leaves a switch alone that is being saved.
 */
export function infoToggle(info, save) {
  const about = infoButton(info);
  const input = h('input', { type: 'checkbox', role: 'switch' });
  const title = h('span', { class: 'toggle-title', text: info.name });
  let saving = false;
  let stored = false;
  input.addEventListener('change', async () => {
    if (saving) { // one at a time
      input.checked = !input.checked;
      return;
    }
    saving = true;
    input.setAttribute('aria-busy', 'true');
    const wanted = input.checked;
    try {
      if (await save(wanted)) stored = wanted;
    } finally {
      saving = false;
      input.removeAttribute('aria-busy');
      input.checked = stored;
    }
  });
  const node = h('div', { class: 'info-toggle' },
    h('div', { class: 'info-head' },
      h('label', { class: 'toggle-row' }, h('span', { class: 'switch' }, input, h('span', { class: 'switch-track' })), h('span', { class: 'toggle-text' }, title)),
      about.button),
    about.panel);
  return {
    node,
    input,
    panel: about.panel,
    update: about.update,
    set(on) {
      stored = on;
      if (!saving) input.checked = on;
    },
  };
}
