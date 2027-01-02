// Teams > Organisation: the org chart as a nested list, the switch for messages, limits and today's usage.

import { api } from '../api.js';
import { add, h, button, icon, replace, statusLabel, setStatusClass } from '../dom.js';
import { avatar } from '../avatars.js';
import { getProgram, programList, state } from '../store.js';
import { act } from '../modal.js';
import { LIMIT_LABELS, flatTree, neighbour, templateOf, unitTree, usageRows } from '../teams-model.js';
import { emptyNote, infoIcon, patchList, saveChange, section, setText, switchRow } from './teams-parts.js';
import {
  addProgramDialog, addUnitDialog, deleteUnitDialog, limitsDialog, managerDialog, moveMemberDialog, moveUnitDialog, removeMemberDialog,
  gpuHoursDialog, renameUnitDialog, switchOffDialog, switchOnDialog, templateDialog,
} from './teams-org-dialogs.js';
import { openTeamGallery } from './teams-gallery.js';
import { hasInstructions, openInstructions } from './teams-instructions.js';

/** The button to a program's instructions; only for programs from a ready-made team. */
function instructionsButton(programId) {
  const node = button('Instructions', { icon: 'file', cls: 'ghost small', onClick: () => openInstructions(programId) });
  return {
    node,
    patch() {
      const program = getProgram(programId);
      node.hidden = !hasInstructions(program);
      node.setAttribute('aria-label', `Instructions of ${program?.name || `Program ${programId}`}`);
    },
  };
}

/** A program in the chart: picture, name as a link to its chat, status; kept current by patch(). */
function programChip(id, extra = null) {
  const slot = h('span', { class: 'org-avatar' });
  const link = h('a', { class: 'org-program-name', href: `#/program/${id}/chat` });
  const status = h('span', { class: 'org-status' }, h('span', { class: 'dot' }), h('span'));
  const node = h('div', { class: 'org-program' }, slot, link, status, extra);
  let badge = '';
  return {
    node,
    link,
    patch() {
      const program = getProgram(id);
      const key = `${program?.name}\n${program?.color}\n${program?.avatar_version || ''}`;
      if (key !== badge) {
        badge = key;
        replace(slot, avatar(program || { name: '?' }, 'sm'));
      }
      setText(link, program?.name || `Program ${id}`);
      setStatusClass(status, program?.status);
      setText(status.lastChild, statusLabel(program?.status));
    },
  };
}

export function mountTeamOrg(container, ctx) {
  const units = new Map(); // unit id → entry of the row, in whatever list it is
  const topEntries = new Map();
  const looseEntries = new Map();

  // --- messages on and off ---
  const toggle = h('input', { type: 'checkbox', role: 'switch' });
  const toggleHint = h('p', { class: 'hint', role: 'status' });
  toggle.addEventListener('click', (e) => {
    // The switch shows what the server has: it only moves after the dialog, when the page has loaded again.
    e.preventDefault();
    if (ctx.data.enabled) switchOffDialog(ctx);
    else switchOnDialog(ctx);
  });
  const switchCard = h('section', { class: 'card team-switch', 'aria-label': 'Messages between programs' },
    switchRow(toggle, {
      title: 'Messages between programs',
      info: 'While this is on, programs can send each other notes, questions and tasks, and a message can start a run. Who may write to whom follows from the units here and the rules under "Who can talk". While it is off, nothing is sent or delivered, and you can still set everything up.',
    }), toggleHint);

  // --- the chart ---
  const top = h('ul', { class: 'org-tree', 'aria-label': 'Units' });
  const chartEmpty = h('div', { class: 'team-empty org-empty', hidden: true },
    h('p', { text: 'No units yet. A unit is a group of programs with a manager, such as Marketing or Support.' }),
    h('div', { class: 'team-card-actions' },
      button('Add starter units', { icon: 'bolt', cls: 'primary', onClick: (e) => addStarter(e.currentTarget) }),
      h('span', { class: 'hint', text: 'R&D, Marketing, Accounting, Coding, Sales, Support and Feature requests, all empty.' })));
  const starterBtn = button('Starter units', { icon: 'bolt', cls: 'ghost small', title: 'Add the usual units that are not there yet', onClick: () => addStarter(starterBtn) });
  const addUnit = (parentId) => addUnitDialog(ctx, parentId, focusUnit, (template, place) => openGallery({ template, parentId: place }));
  const openGallery = (options) => openTeamGallery({
    navigate: ctx.navigate, openSettings: ctx.openSettings, starter: () => addStarter(galleryBtn), unit: () => addUnit(null),
  }, options);
  const addUnitBtn = button('Add unit', { icon: 'plus', cls: 'small', onClick: () => addUnit(null) });
  const galleryBtn = button('Add a team', { icon: 'team', cls: 'small', onClick: () => openGallery() });
  const chart = section('Org chart', { action: h('div', { class: 'team-card-actions' }, starterBtn, galleryBtn, addUnitBtn) }, chartEmpty, top);

  const loose = h('ul', { class: 'org-loose' });
  const looseSection = section('Not in a unit', { hint: 'These programs write to nobody, unless a rule under "Who can talk" says so.' }, loose);

  // --- limits and usage ---
  const usage = h('div', { class: 'org-usage' });
  const usageEntries = new Map();
  const reached = h('p', { class: 'team-warn', role: 'status', hidden: true });
  const limitsSection = section('Limits and usage', {
    hint: 'Limits keep programs from flooding each other or using up your model budget.',
    action: button('Change limits', { icon: 'settings', cls: 'small', onClick: () => limitsDialog(ctx) }),
  }, usage, reached);

  add(container, h('div', { class: 'team-page' }, switchCard, chart, looseSection, limitsSection));

  async function addStarter(btn) {
    const result = await act(btn, () => saveChange(ctx, [{ op: 'unit.starter' }], 'Units not added'));
    if (result) focusUnit(result.created.unit_ids[0]);
  }

  function focusUnit(id) {
    const entry = units.get(id);
    if (entry) entry.focus();
    else addUnitBtn.focus();
  }

  function memberRow(unitId, programId) {
    const name = () => ctx.programName(programId);
    const move = button('Move', { cls: 'ghost small', onClick: () => moveMemberDialog(ctx, unitId, programId, (to) => units.get(to)?.focusMember(programId)) });
    const remove = button('Remove', { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => {
      const ids = ctx.unit(unitId)?.member_ids || [];
      const next = neighbour(ids, programId);
      removeMemberDialog(ctx, unitId, programId, () => units.get(unitId)?.focusMember(next));
    } });
    const texts = instructionsButton(programId);
    const chip = programChip(programId, h('span', { class: 'org-member-actions' }, texts.node, move, remove));
    return {
      node: h('li', null, chip.node),
      link: chip.link,
      patch() {
        chip.patch();
        texts.patch();
        move.setAttribute('aria-label', `Move ${name()} to another unit`);
        remove.setAttribute('aria-label', `Remove ${name()} from this unit`);
        remove.title = `Remove ${name()} from this unit`;
      },
    };
  }

  function unitRow(first) {
    const { id } = first.unit;
    const title = h('h3', { class: 'org-name', tabIndex: -1 });
    const paused = h('span', { class: 'badge badge-zip', text: 'Paused', hidden: true });
    const purpose = h('p', { class: 'hint org-purpose' });
    const managerSlot = h('div');
    const talk = h('p', { class: 'hint' });
    const members = h('ul', { class: 'org-members' });
    const memberEntries = new Map();
    const noMembers = h('p', { class: 'hint', text: 'No members yet.' });
    const below = h('ul', { class: 'org-tree' });
    const belowEntries = new Map();
    let manager = null; // {id, chip}

    const pauseBtn = button('Pause', { icon: 'pause', cls: 'ghost small' });
    pauseBtn.addEventListener('click', () => act(pauseBtn, async () => {
      const isPaused = ctx.data.paused_unit_ids.includes(id);
      await api.post(`/api/teams/units/${id}/${isPaused ? 'resume' : 'pause'}`);
      await ctx.reload();
    }, { failure: 'Not changed' }));
    const addBtn = button('Add program', { icon: 'plus', cls: 'ghost small', onClick: () => addProgramDialog(ctx, { unitId: id }, (unitId, programId) => units.get(unitId)?.focusMember(programId)) });
    const gone = () => {
      const keys = flatTree(unitTree(ctx.data.units)).map((n) => n.unit.id);
      return neighbour(keys, id);
    };
    const more = h('div', { class: 'org-more', id: `org-more-${id}`, hidden: true },
      button('Name and purpose', { icon: 'edit', cls: 'ghost small', onClick: () => renameUnitDialog(ctx, id) }),
      button('Set manager', { icon: 'key', cls: 'ghost small', onClick: () => managerDialog(ctx, id) }),
      button('Who writes to whom', { icon: 'link', cls: 'ghost small', onClick: () => templateDialog(ctx, id) }),
      button('GPU hours', { icon: 'clock', cls: 'ghost small', onClick: () => gpuHoursDialog(ctx, id) }),
      button('Move to…', { icon: 'chevron', cls: 'ghost small', onClick: () => moveUnitDialog(ctx, id, () => focusUnit(id)) }),
      button('Add unit below', { icon: 'plus', cls: 'ghost small', onClick: () => addUnit(id) }),
      button('Delete', { icon: 'trash', cls: 'ghost small danger', onClick: () => {
        const next = gone();
        deleteUnitDialog(ctx, id, () => focusUnit(next));
      } }));
    const moreBtn = h('button', { type: 'button', class: 'ghost small', 'aria-expanded': 'false', 'aria-controls': more.id }, icon('edit'), h('span', { class: 'btn-label', text: 'Edit' }));
    moreBtn.addEventListener('click', () => {
      more.hidden = !more.hidden;
      moreBtn.setAttribute('aria-expanded', String(!more.hidden));
    });

    const card = h('div', { class: 'org-unit' },
      h('div', { class: 'org-head' }, h('div', { class: 'org-title' }, title, paused), h('div', { class: 'org-actions' }, pauseBtn, addBtn, moreBtn)),
      more, purpose, managerSlot, members, noMembers, talk);
    return {
      node: h('li', { class: 'org-node' }, card, below),
      focus: () => title.focus(),
      focusMember: (programId) => (memberEntries.get(programId)?.link || title).focus(),
      patch(item) {
        const { unit } = item;
        units.set(id, this);
        setText(title, unit.name);
        setText(purpose, unit.purpose || '');
        purpose.hidden = !unit.purpose;
        const isPaused = ctx.data.paused_unit_ids.includes(id);
        card.classList.toggle('is-paused', isPaused);
        paused.hidden = !isPaused;
        const word = isPaused ? 'Resume' : 'Pause';
        if (pauseBtn.lastChild.textContent !== word) replace(pauseBtn, icon(isPaused ? 'play' : 'pause'), h('span', { class: 'btn-label', text: word }));
        pauseBtn.title = isPaused ? 'Let the programs in this unit and below it go on' : 'Pause every program in this unit and below it';
        for (const [btn, what] of [[pauseBtn, word], [addBtn, 'Add a program to'], [moreBtn, 'Edit']]) btn.setAttribute('aria-label', `${what} ${unit.name}`);
        if (manager === null || manager.id !== unit.manager_id) {
          const texts = unit.manager_id == null ? null : instructionsButton(unit.manager_id);
          manager = { id: unit.manager_id, texts, chip: texts && programChip(unit.manager_id, [h('span', { class: 'badge badge-pin', text: 'Manager' }), h('span', { class: 'org-member-actions' }, texts.node)]) };
          replace(managerSlot, manager.chip ? manager.chip.node : h('p', { class: 'hint', text: 'No manager.' }));
        }
        if (manager.chip) {
          manager.chip.patch();
          manager.texts.patch();
        }
        // The manager has a line of its own, also when it is a member as well.
        const people = unit.member_ids.filter((p) => p !== unit.manager_id);
        patchList(members, memberEntries, people, (p) => p, (p) => memberRow(id, p));
        noMembers.hidden = people.length > 0;
        setText(talk, `Who writes to whom: ${templateOf(unit.template).label}`);
        patchList(below, belowEntries, item.children, (n) => n.unit.id, unitRow);
        below.hidden = !item.children.length;
      },
    };
  }

  function looseRow(programId) {
    const btn = button('Add to a unit', { cls: 'ghost small', onClick: () => addProgramDialog(ctx, { programId }, (unitId) => units.get(unitId)?.focusMember(programId)) });
    const chip = programChip(programId, h('span', { class: 'org-member-actions' }, btn));
    return {
      node: h('li', null, chip.node),
      patch() {
        chip.patch();
        btn.hidden = !ctx.data.units.length;
        btn.setAttribute('aria-label', `Add ${ctx.programName(programId)} to a unit`);
      },
    };
  }

  function usageRow(first) {
    const bar = h('progress', { class: 'org-meter', max: 100, 'aria-hidden': 'true' });
    const text = h('span', { class: 'host-text' });
    const info = infoIcon(first.label, first.hint);
    const row = h('div', { class: 'host-row' }, h('span', { class: 'host-label', text: first.label }), bar, text, info.btn);
    return {
      node: h('div', { class: 'info-block' }, row, info.text),
      patch(item) {
        bar.value = item.percent;
        row.classList.toggle('is-hot', item.percent >= 90);
        setText(text, item.text);
      },
    };
  }

  function update() {
    const { data } = ctx;
    toggle.checked = data.enabled;
    toggle.disabled = !data.available && !data.enabled;
    setText(toggleHint, data.enabled ? 'On. Programs write to each other within the links under "Who can talk".'
      : data.available ? 'Off. Nothing is sent or delivered.' : 'Messages cannot be switched on in this version yet. You can already set up your units.');
    const tree = unitTree(data.units);
    for (const id of units.keys()) if (!data.units.some((u) => u.id === id)) units.delete(id);
    patchList(top, topEntries, tree, (n) => n.unit.id, unitRow);
    chartEmpty.hidden = tree.length > 0;
    top.hidden = !tree.length;
    starterBtn.hidden = !tree.length;
    const placed = new Set(data.units.flatMap((u) => [u.manager_id, ...u.member_ids]));
    const free = programList().map((p) => p.id).filter((id) => !placed.has(id));
    patchList(loose, looseEntries, free, (id) => id, looseRow);
    looseSection.hidden = !free.length;
    patchList(usage, usageEntries, usageRows(data), (r) => r.id, usageRow);
    const over = data.activity ? data.activity.reached : [];
    reached.hidden = !over.length;
    setText(reached, over.length ? `Reached now: ${over.map((n) => LIMIT_LABELS[n]?.label || n).join(', ')}. New runs wait until this falls.` : '');
    // The gallery has just made this unit and sent the user here.
    if (state.showUnit != null && units.has(state.showUnit)) {
      const id = state.showUnit;
      state.showUnit = null;
      focusUnit(id);
    }
  }

  if (!programList().length) add(chart, emptyNote('You have no programs yet. Create one first, then put it in a unit.'));
  update();
  return { update, setRoute() {}, destroy() {} };
}
