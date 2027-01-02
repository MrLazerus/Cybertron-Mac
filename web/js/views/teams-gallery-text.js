// One instruction text: read it, edit it, save it, put the default back. Used for the texts of the ready-made
// teams (teams-gallery-detail.js) and for the files of a program (teams-instructions.js), each with its list.

import { errorText } from '../api.js';
import { h, button, icon, replace, busy } from '../dom.js';
import { nextId } from '../forms.js';
import { setMarkdown } from '../markdown.js';
import { confirmDialog, toast, toastError } from '../modal.js';
import { textNotice, textProblem, textState } from '../templates-model.js';
import { setText } from './teams-parts.js';

const VIEWS = [['read', 'Read'], ['edit', 'Edit'], ['standard', 'Default']];

/**
 * options: note (a sentence under the text about what saving does), max (characters, 0: no limit),
 * onChanged(key, state) after a save or a reset.
 * open(item) shows item: {key, title, badges, load(), save(text, state), reset()}; load and reset resolve with
 * what the server says about the text, save with that or with nothing (then it is loaded again).
 * Returns {node, open(item), key, canLeave(), isDirty(), focus(), destroy()}.
 */
export function textPanel({ note = '', max = 0, onChanged = () => {} } = {}) {
  let item = null;
  let text = null; // textState() of the open item
  let view = 'read';
  let asked = 0;

  const title = h('h3', { class: 'tpl-text-title', tabIndex: -1, id: nextId('tpl-text') });
  const dirtyDot = h('span', { class: 'dirty-dot', hidden: true, title: 'Unsaved changes' });
  const badges = h('span', { class: 'editor-badges' });
  const tabs = new Map(VIEWS.map(([id, label]) => [id, h('button', { type: 'button', text: label, onClick: () => show(id) })]));
  const views = h('div', { class: 'seg', role: 'group', 'aria-label': 'What to show' }, Array.from(tabs.values()));
  const save = button('Save', { icon: 'check', cls: 'primary small', onClick: () => store() });
  const reset = button('Reset to default', { icon: 'reset', cls: 'small', onClick: () => putBack() });
  const notice = h('div', { role: 'status' });
  const problem = h('p', { class: 'field-error', role: 'alert', id: nextId('tpl-problem') });
  const area = h('textarea', { class: 'tpl-text-edit', spellcheck: false, 'aria-labelledby': title.id, 'aria-describedby': problem.id });
  const reader = h('div', { class: 'tpl-text-read md', tabIndex: 0, role: 'region', 'aria-labelledby': title.id });
  const foot = h('p', { class: 'hint' });
  const head = h('div', { class: 'tpl-text-head' }, h('div', { class: 'tpl-text-name' }, title, dirtyDot, badges), h('div', { class: 'tpl-text-tools' }, views, reset, save));
  const body = h('div', { class: 'tpl-text-body' });
  const node = h('div', { class: 'tpl-text' }, head, notice, body, problem, foot);

  const isDirty = () => Boolean(text) && area.value !== text.content;

  function renderHead() {
    const dirty = isDirty();
    const differs = Boolean(text) && text.differs;
    dirtyDot.hidden = !dirty;
    save.hidden = !text;
    save.disabled = !dirty;
    reset.hidden = !differs;
    tabs.get('edit').hidden = !text;
    tabs.get('standard').hidden = !differs;
    views.hidden = tabs.get('edit').hidden && tabs.get('standard').hidden;
    for (const [id, tab] of tabs) {
      tab.classList.toggle('is-on', id === view);
      tab.setAttribute('aria-pressed', String(id === view));
    }
    replace(badges, (item.badges || []).map((b) => h('span', { class: 'badge badge-program', text: b })),
      text && text.edited ? h('span', { class: 'badge badge-zip', text: 'Edited' }) : null,
      text && text.missing ? h('span', { class: 'badge badge-off', text: 'Missing' }) : null);
    const length = (view === 'standard' ? text?.standard : area.value) || '';
    setText(foot, text ? [`${length.length.toLocaleString('en')}${max ? ` of ${max.toLocaleString('en')}` : ''} characters.`, note].filter(Boolean).join(' ') : '');
  }

  function renderNotice() {
    const words = textNotice(text);
    replace(notice, words ? h('div', { class: 'callout' }, icon('info'), h('div', null, h('p', { text: words }))) : null);
  }

  function render() {
    renderHead();
    renderNotice();
    if (view === 'edit') {
      if (area.parentNode !== body) replace(body, area);
    } else {
      setMarkdown(reader, view === 'standard' ? text.standard : area.value);
      if (reader.parentNode !== body) replace(body, reader);
      reader.scrollTop = 0;
    }
  }

  function show(next) {
    if (!text) return;
    view = next;
    render();
    if (view === 'edit') area.focus();
  }

  function take(data) {
    text = textState(data);
    area.value = text.content;
    text.content = area.value; // the box has its own idea of line ends, which is not a change by the user
    problem.textContent = '';
    if (view === 'standard' && !text.differs) view = 'read';
    render();
  }

  async function load() {
    const mine = (asked += 1);
    text = null;
    area.value = '';
    problem.textContent = '';
    renderHead();
    replace(notice);
    replace(body, h('div', { class: 'state-block' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading…' })));
    try {
      const data = await item.load();
      if (mine !== asked) return;
      take(data);
      area.setSelectionRange(0, 0); // or "Edit" would open at the end of the text
    } catch (err) {
      if (mine !== asked) return;
      replace(body, h('div', { class: 'state-block is-error' }, icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(err) }),
        button('Retry', { icon: 'restart', onClick: load })));
    }
  }

  async function store() {
    if (!isDirty() || save.disabled) return;
    const wrong = textProblem(area.value, max);
    problem.textContent = wrong;
    if (wrong) {
      show('edit');
      return;
    }
    const { key, title: name } = item;
    const sent = area.value;
    const from = item;
    area.readOnly = true; // what is typed during the save would be lost when the answer is shown
    try {
      let stale = false;
      const data = await busy(save, async () => {
        const answer = await from.save(sent, text);
        if (answer) return answer;
        try {
          return await from.load();
        } catch (err) { // the text is saved all the same
          console.warn('text not loaded again', err);
          stale = true;
          return { content: sent, default: text && text.standard, edited: true, default_changed: Boolean(text && text.newer) };
        }
      });
      if (item !== from) return;
      take(data);
      onChanged(key, text);
      if (stale) toast(`${name} saved. Its state could not be loaded again, so what is shown about the default may be old.`, { kind: 'ok' });
      else toast(text.edited ? `${name} saved.` : `${name} is the default again.`, { kind: 'ok' });
    } catch (err) {
      if (item === from) problem.textContent = `Not saved: ${errorText(err)}`;
    } finally {
      area.readOnly = false;
      if (text) renderHead();
    }
  }

  async function putBack() {
    const from = item;
    const yes = await confirmDialog({
      title: 'Reset to default',
      message: `Put the default of "${from.title}" back?`,
      detail: text.missing ? 'The file is written again with the default text.' : 'The text you have now is deleted. This cannot be undone.',
      confirmLabel: 'Reset',
      danger: true,
    });
    if (!yes || item !== from) return;
    try {
      const data = await busy(reset, () => from.reset());
      if (item !== from) return;
      view = 'read';
      if (data && typeof data.content === 'string') take(data);
      else await load();
      if (text) onChanged(from.key, text);
      toast(`${from.title} is the default again.`, { kind: 'ok' });
      title.focus({ preventScroll: true }); // the button that was pressed is gone
    } catch (err) {
      toastError(err, 'Not reset');
    }
  }

  area.addEventListener('input', () => {
    problem.textContent = '';
    renderHead();
  });
  area.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
      e.preventDefault();
      store();
    }
  });

  // Reloading or closing the page asks, too, as in the Brain tab.
  const beforeUnload = (e) => {
    if (isDirty()) {
      e.preventDefault();
      e.returnValue = '';
    }
  };
  window.addEventListener('beforeunload', beforeUnload);

  return {
    node,
    destroy: () => window.removeEventListener('beforeunload', beforeUnload),
    get key() {
      return item ? item.key : null;
    },
    open(next) {
      item = next;
      view = 'read';
      setText(title, next.title);
      return load();
    },
    focus: () => title.focus(),
    /** Promise<boolean>: false when there is unsaved text and the user wants to keep it. */
    async canLeave() {
      if (!isDirty()) return true;
      const yes = await confirmDialog({
        title: 'Unsaved changes', message: `Discard your changes to ${item.title}?`, confirmLabel: 'Discard', cancelLabel: 'Keep editing', danger: true,
      });
      if (yes && text) { // gone for good, also when what comes next cannot be loaded
        area.value = text.content;
        problem.textContent = '';
        render();
      }
      return yes;
    },
    isDirty,
  };
}

/** The list beside a text panel. sections: [{label, items: [{key, title, summary, badges, edited, newer, missing}]}]. */
export function textList(label, onPick) {
  const node = h('nav', { class: 'tpl-list', 'aria-label': label });
  const rows = new Map();
  return {
    node,
    render(sections, current) {
      const focused = [...rows].find(([, row]) => row === document.activeElement)?.[0];
      rows.clear();
      replace(node, sections.map((section) => h('section', { class: 'tpl-list-part' },
        section.label ? h('h3', { class: 'label', text: section.label }) : null,
        h('ul', null, section.items.map((item) => {
          const row = h('button', { type: 'button', class: ['tpl-row', item.key === current ? 'is-active' : ''], 'aria-current': item.key === current ? 'true' : null, onClick: () => onPick(item) },
            h('span', { class: 'tpl-row-head' }, h('span', { class: 'tpl-row-name', text: item.title }),
              (item.badges || []).map((b) => h('span', { class: ['badge', b === 'Lead' ? 'badge-pin' : b === 'Checker' ? 'badge-user' : ''], text: b })),
              item.edited ? h('span', { class: 'badge badge-zip', text: 'Edited' }) : null,
              item.missing ? h('span', { class: 'badge badge-off', text: 'Missing' }) : null,
              item.newer ? h('span', { class: 'badge badge-program', text: 'New default' }) : null),
            item.summary ? h('span', { class: 'hint', text: item.summary }) : null);
          rows.set(item.key, row);
          return h('li', null, row);
        })))));
      if (focused != null) rows.get(focused)?.focus({ preventScroll: true });
    },
    focus: (key) => (rows.get(key) || rows.values().next().value)?.focus(),
  };
}
