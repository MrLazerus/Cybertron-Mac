// The instructions of a program that was made from a ready-made team: each file with its state, to read, to edit
// and to put back. Opened from the unit's card in Teams > Organisation and from the program's Brain tab.

import { api, errorText, listOf } from '../api.js';
import { h, button, icon, replace } from '../dom.js';
import { openModal } from '../modal.js';
import { getProgram } from '../store.js';
import { MAX_TEXT } from '../templates-model.js';
import { textList, textPanel } from './teams-gallery-text.js';

const NOTE = 'The program works with your text from its next answer on.';

/** Whether a program has instructions from a ready-made team. */
export const hasInstructions = (program) => Boolean(program && program.template);

export function openInstructions(programId) {
  const id = Number(programId);
  let files = [];
  let open = true;
  let closing = false;
  const name = getProgram(id)?.name || `Program ${id}`;

  const about = h('p', { class: 'modal-text' });
  const list = textList(`Instructions of ${name}`, async (item) => {
    if (item.key === panel.key || !(await panel.canLeave())) return;
    show(item);
    panel.focus();
    panel.node.scrollIntoView({ block: 'nearest' });
  });
  const panel = textPanel({
    note: NOTE,
    max: MAX_TEXT,
    onChanged(key, text) {
      files = files.map((f) => (f.name === key ? { ...f, state: text.missing ? 'missing' : text.edited ? 'edited' : 'default', default_changed: text.newer } : f));
      renderList();
    },
  });
  const stage = h('div', { class: 'tpl-stage' });
  const close = button('Close', { onClick: () => leave() });

  const items = () => files.map((f) => ({
    key: f.name, title: f.title || f.name, summary: f.title && f.title !== f.name ? f.name : '', edited: f.state === 'edited', missing: f.state === 'missing', newer: f.default_changed,
  }));
  const renderList = () => list.render([{ label: '', items: items() }], panel.key);

  function show(item) {
    const url = `/api/programs/${id}/instructions/${encodeURIComponent(item.key)}`;
    panel.open({
      key: item.key,
      title: item.title,
      load: () => api.get(url),
      async save(content, text) {
        // A file that was deleted is made anew: it has to be one the program always reads, as before.
        await api.put(`/api/programs/${id}/brain/${encodeURIComponent(item.key)}`, text.missing ? { content, mode: 'always' } : { content });
        return null; // the answer says nothing about the default: load it again
      },
      reset: () => api.post(`/api/programs/${id}/instructions/${encodeURIComponent(item.key)}/reset`),
    });
    renderList();
  }

  async function load() {
    replace(stage, h('div', { class: 'state-block' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading the instructions…' })));
    try {
      const data = await api.get(`/api/programs/${id}/instructions`);
      if (!open) return;
      files = listOf(data, 'files');
      const made = data.template;
      about.textContent = made ? `${name} is the ${made.title} of a team made from ${made.name}. What you change here counts for this program only.` : '';
      about.hidden = !made;
      if (!files.length) {
        replace(stage, h('div', { class: 'state-block' }, h('p', { class: 'empty', text: 'No instructions from a team' }),
          h('p', { text: 'This program was not made from a ready-made team. Its own files are in the Brain tab.' })));
        return;
      }
      replace(stage, h('div', { class: 'tpl-split' }, list.node, panel.node));
      show(items()[0]);
      list.focus(items()[0].key);
    } catch (err) {
      if (!open) return;
      replace(stage, h('div', { class: 'state-block is-error' }, icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(err) }),
        button('Retry', { icon: 'restart', onClick: load })));
    }
  }

  async function leave() {
    if (!(await panel.canLeave())) return;
    closing = true;
    modal.close();
  }

  const modal = openModal({
    title: `Instructions: ${name}`,
    cls: 'modal-gallery',
    body: [about, stage],
    actions: [close],
    guard: () => {
      if (closing || !panel.isDirty()) return true;
      leave();
      return false;
    },
    onClose: () => {
      open = false;
      panel.destroy();
    },
  });
  about.hidden = true;
  load();
}
