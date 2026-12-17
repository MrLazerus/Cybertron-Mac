// "Shared with": the audience of a shared brain file or shared resource (SPEC Deviations
// "Audience of shared items"). null = every program (also those created later); a list of
// program ids = those programs only ([] = nobody). The server enforces it; this is the editor.
//
//   audienceLabel(audience)            "All programs" / "1 program" / "3 programs" / "No programs"
//   audienceNames(audience, programs)      the names behind the label (tooltip)
//   sameAudience(a, b)                 equal after normalising
//   normalizeAudience(raw)             null or sorted unique positive integers
//   liveAudience(audience, programs)       the same without ids of programs that no longer exist
//   editAudience({...})                the "Shared with" dialog; resolves when it closes

import { h, button, busy } from './dom.js';
import { avatar } from './avatars.js';
import { programList } from './store.js';
import { openModal, toastError } from './modal.js';

export const LATER_HINT = 'Programs created later receive "All programs" items only.';

export function normalizeAudience(raw) {
  if (!Array.isArray(raw)) return null;
  const ids = new Set();
  for (const value of raw) {
    const n = Number(value);
    if (Number.isInteger(n) && n > 0) ids.add(n);
  }
  return Array.from(ids).sort((a, b) => a - b);
}

/**
 * The audience without ids that are not in `programs` ([{id}], the current programs). A view that
 * was open while a program was deleted still holds its id; the server refuses unknown ids, and
 * the dialog cannot show (or untick) them. null stays null.
 */
export function liveAudience(audience, programs) {
  const ids = normalizeAudience(audience);
  if (ids === null) return null;
  const known = new Set((programs || []).map((b) => Number(b.id)));
  return ids.filter((id) => known.has(id));
}

export function audienceLabel(audience) {
  const ids = normalizeAudience(audience);
  if (ids === null) return 'All programs';
  if (!ids.length) return 'No programs';
  return `${ids.length} program${ids.length === 1 ? '' : 's'}`;
}

/** Names of the programs in the audience, in the order of `programs` ([{id, name}]). */
export function audienceNames(audience, programs) {
  const ids = normalizeAudience(audience);
  if (ids === null) return 'Every program, including programs created later';
  if (!ids.length) return 'Shared with no program';
  const wanted = new Set(ids);
  return (programs || []).filter((b) => wanted.has(b.id)).map((b) => b.name).join(', ');
}

export function sameAudience(a, b) {
  const x = normalizeAudience(a);
  const y = normalizeAudience(b);
  if (x === null || y === null) return x === y;
  return x.length === y.length && x.every((v, i) => v === y[i]);
}

/** The compact chip shown on a list row; clicking it opens the dialog. */
export function audienceChip(audience, onClick, { disabled = false } = {}) {
  const ids = normalizeAudience(audience);
  return h('button', {
    type: 'button',
    class: ['badge', 'audience-chip', ids === null ? 'is-all' : (ids.length ? 'is-some' : 'is-none')],
    title: `Shared with: ${audienceNames(audience, programList())}. Click to change.`,
    'aria-label': `Shared with ${audienceLabel(audience)}. Change`,
    text: audienceLabel(audience),
    disabled,
    onClick,
  });
}

/**
 * The "Shared with" dialog for one item. options:
 *   itemName          shown in the title
 *   audience          the current audience
 *   save(audience)    Promise; called with the new audience when the user presses Save. A
 *                     rejection keeps the dialog open and shows the error.
 * Resolves with the saved audience, or undefined when the dialog was closed without saving.
 */
export function editAudience({ itemName, audience, save }) {
  return new Promise((resolve) => {
    const programs = programList();
    const start = normalizeAudience(audience);
    // Ids of programs deleted since the audience was loaded are dropped: they have no checkbox
    // and the server would refuse them. Save stays enabled when that changes the list.
    const live = liveAudience(start, programs);
    const stale = start === null ? 0 : start.length - live.length;
    // Unticking "All programs" starts from every current program, so the next click on Save
    // does not silently mean "nobody".
    const chosen = new Set(live === null ? programs.map((b) => b.id) : live);
    let saved;

    const all = h('input', { type: 'checkbox', checked: start === null });
    const rows = programs.map((program) => {
      const box = h('input', { type: 'checkbox', checked: chosen.has(program.id), value: String(program.id) });
      box.addEventListener('change', () => {
        if (box.checked) chosen.add(program.id);
        else chosen.delete(program.id);
        sync();
      });
      return { program, box, node: h('li', null, h('label', { class: 'audience-program' }, box, avatar(program, 'sm'), h('span', { text: program.name }))) };
    });
    const list = h('ul', { class: 'audience-list', role: 'group', 'aria-label': 'Programs' }, rows.map((r) => r.node));
    const summary = h('p', { class: 'hint audience-summary', role: 'status' });
    const saveBtn = button('Save', { icon: 'check', cls: 'primary' });
    const cancel = button('Cancel', { cls: 'ghost' });

    const current = () => (all.checked ? null : Array.from(chosen).sort((a, b) => a - b));
    function sync() {
      list.classList.toggle('is-off', all.checked);
      for (const r of rows) r.box.disabled = all.checked;
      const next = current();
      summary.textContent = next === null
        ? 'Every program gets this item, including programs created later.'
        : (next.length ? `Only the ${next.length} ticked program${next.length === 1 ? ' gets' : 's get'} this item.`
          : 'No program gets this item.');
      saveBtn.disabled = sameAudience(next, start);
    }
    all.addEventListener('change', sync);

    const modal = openModal({
      title: `Shared with — ${itemName}`,
      cls: 'modal-sm audience-modal',
      body: [
        h('label', { class: 'audience-all' }, all, h('span', { text: 'All programs' })),
        programs.length ? list : h('p', { class: 'hint', text: 'There are no programs yet.' }),
        stale ? h('p', { class: 'hint', text: `${stale} deleted program${stale === 1 ? ' is' : 's are'} taken off the list when you save.` }) : null,
        summary,
        h('p', { class: 'hint', text: LATER_HINT }),
      ],
      actions: [cancel, saveBtn],
      onClose: () => resolve(saved),
    });
    cancel.addEventListener('click', () => modal.close());
    saveBtn.addEventListener('click', async () => {
      const next = current();
      try {
        await busy(saveBtn, () => save(next));
      } catch (err) {
        toastError(err, 'Could not save who it is shared with');
        return;
      }
      saved = next;
      modal.close();
    });
    sync();
  });
}
