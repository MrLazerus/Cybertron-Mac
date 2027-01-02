// "Heavy coding" in a program's Settings tab: the switch of the Code tab's agent (SPEC "Deviations", Code tab).

import { api, errorText } from './api.js';
import { button, h } from './dom.js';
import { nextId } from './forms.js';
import { confirmDialog, toast, toastError } from './modal.js';

const ABOUT = [
  'Heavy coding turns on the coding agent in the Code tab. You give it a coding task, and it works on its own for a long time: it reads and changes files, and runs builds and tests.',
  'It uses the models you have set up in Cybertron, and much more of them than the chat does. With a paid model that costs more.',
  'It works in this program’s own sandbox. Before anything leaves Cybertron, such as a download or a push, it asks you.',
  'While this is off, the agent does not run. You can still read and edit files in the Code tab.',
];

/** A round i button that opens and closes an explanation below it: works by mouse, touch, keyboard and screen reader. */
export function infoTip(about, paragraphs) {
  const text = h('div', { class: 'info-text', id: nextId('info'), hidden: true }, paragraphs.map((p) => h('p', { class: 'hint', text: p })));
  const btn = button(`What is ${about}?`, { icon: 'info', iconOnly: true, cls: 'ghost small info-btn', onClick: () => set(text.hidden) });
  const set = (on) => {
    text.hidden = !on;
    btn.setAttribute('aria-expanded', String(on));
  };
  btn.setAttribute('aria-controls', text.id);
  btn.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !text.hidden) set(false);
  });
  set(false);
  return { btn, text };
}

/** The card. subs: the scope of the view. */
export function heavyCodingCard(programId, subs, nameOf) {
  const base = `/api/programs/${programId}/code`;
  const input = h('input', { type: 'checkbox', role: 'switch', disabled: true });
  const state = h('span', { class: 'hint', text: 'Loading…' });
  const again = button('Try again', { icon: 'restart', cls: 'small', onClick: () => load() });
  const tip = infoTip('Heavy coding', ABOUT);
  const role = h('p', { class: 'hint', hidden: true, text: 'This program has a coding role in a Software Engineering team, so Cybertron turns this on when the team is set up. What you choose here afterwards stays.' });
  let on = false;

  function show(value) {
    on = Boolean(value);
    input.checked = on;
    input.disabled = false;
    again.hidden = true;
    state.textContent = on ? 'On: the coding agent in the Code tab can work.' : 'Off: the coding agent does not run. Files in the Code tab can still be read and edited.';
  }

  async function load() {
    again.hidden = true;
    try {
      const data = await api.get(base);
      role.hidden = !data.coding_role;
      show(data.heavy_coding);
    } catch (err) {
      state.textContent = errorText(err);
      again.hidden = false;
    }
  }

  input.addEventListener('change', async () => {
    const wanted = input.checked;
    input.checked = on; // until it is really so
    if (wanted && !(await confirmDialog({
      title: 'Turn on Heavy coding?',
      message: `The coding agent in ${nameOf()}’s Code tab can then work on coding tasks on its own: it changes files and runs commands in the program’s sandbox.`,
      detail: 'It uses your models a lot, which costs more with a paid model. It asks you before anything leaves Cybertron. You can turn it off here at any time.',
      confirmLabel: 'Turn on',
    }))) return;
    input.disabled = true;
    try {
      show((await api.put(`${base}/settings`, { heavy_coding: wanted })).heavy_coding);
      toast(wanted ? 'Heavy coding is on. Open the Code tab to start.' : 'Heavy coding is off.', { kind: 'ok' });
    } catch (err) {
      show(on);
      toastError(err, 'Not changed');
    }
    input.focus();
  });
  subs.on('code.settings', (data) => {
    if (data.program_id === programId) show(data.heavy_coding);
  });
  load();

  return h('div', { class: 'card stack' },
    h('h2', { text: 'Code tab' }),
    h('div', { class: 'heavy-row' },
      h('label', { class: 'toggle-row' }, h('span', { class: 'switch' }, input, h('span', { class: 'switch-track' })),
        h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: 'Heavy coding' }), state)),
      tip.btn),
    tip.text, role, h('div', null, again));
}
