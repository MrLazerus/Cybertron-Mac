// Switches with an information button, and switches that ask before they go on (SPEC section 5).
//
// The button is not inside the label of the switch, or a tap on it would flip the switch. Its text is part of the
// page, right below the row: no bubble, nothing that needs a mouse. It says what the switch does, what it installs
// or changes, and how to turn it off.

import { h } from './dom.js';
import { infoButton as aboutButton } from './info.js';
import { toastError } from './modal.js';

let seq = 0;
const uid = (prefix) => `${prefix}-${++seq}`;

const PARTS = [['does', 'What it does'], ['changes', 'What it installs or changes'], ['off', 'How to turn it off']];

/**
 * The information button of info.js for a switch. info: {does, changes, off}, plain sentences.
 * Returns {btn, panel}; the panel belongs right after the row with the button.
 */
export function infoButton(title, info) {
  const about = aboutButton({ ...info, name: title }, PARTS);
  const { button: btn, panel } = about;
  btn.addEventListener('keydown', (e) => {
    // Settings is a dialog, and Esc would close all of it.
    if (e.key !== 'Escape' || panel.hidden) return;
    e.preventDefault();
    e.stopPropagation();
    panel.hidden = true;
    btn.setAttribute('aria-expanded', 'false');
  });
  return { btn, panel };
}

/** The row of a switch that is there already (its label.toggle-row), with an information button next to it. */
export function withInfo(row, title, info) {
  const { btn, panel } = infoButton(title, info);
  return h('div', { class: 'feature-toggle' }, h('div', { class: 'toggle-line' }, row, btn), panel);
}

/**
 * A switch that shows what the server says, and never more than that.
 *   title, hint, info, warn
 *   ask()       → Promise<boolean>: the question before it goes on; off never asks
 *   apply(on)   → Promise<boolean>: does it, and resolves with the state it has now
 *   focusAfter(on)  where the focus goes when it is done; null = back to the switch
 * Returns {node, input, set(on)}.
 */
export function featureToggle({ title, hint = '', info, warn = false, ask = null, apply, focusAfter = null }) {
  const titleId = uid('toggle-title');
  const hintId = uid('toggle-hint');
  const input = h('input', {
    type: 'checkbox', role: 'switch', 'aria-labelledby': titleId, 'aria-describedby': hint ? hintId : null,
  });
  const row = h('label', { class: 'toggle-row' },
    h('span', { class: ['switch', warn ? 'switch-warn' : ''] }, input, h('span', { class: 'switch-track' })),
    h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', id: titleId, text: title }),
      hint ? h('span', { class: 'hint', id: hintId, text: hint }) : null));
  const node = withInfo(row, title, info);
  let on = false;
  let working = false; // not `disabled`: that would take the keyboard focus away

  function set(next) {
    on = Boolean(next);
    input.checked = on;
  }

  async function change(next) {
    working = true;
    try {
      if (next && ask && !(await ask())) return;
      input.setAttribute('aria-busy', 'true');
      set(await apply(next));
    } catch (err) {
      toastError(err);
    } finally {
      working = false;
      input.removeAttribute('aria-busy');
      input.checked = on;
      const target = (focusAfter && focusAfter(on)) || input;
      if (input.isConnected !== false) target.focus();
    }
  }

  input.addEventListener('click', (e) => {
    // It stays as it is until the server has answered, so it never says "on" before anything is on.
    e.preventDefault();
    if (!working) change(!on);
  });
  return { node, input, set };
}
