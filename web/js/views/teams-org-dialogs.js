// The dialogs of Teams > Organisation. What can open or close a link goes through changeDialog, which shows it first.

import { api, errorText } from '../api.js';
import { h, button, busy, replace } from '../dom.js';
import { field, nextId } from '../forms.js';
import { programList } from '../store.js';
import { readHours, unitLine } from '../gpu-texts.js';
import { openModal, confirmDialog, toast, toastError } from '../modal.js';
import { LIMIT_GROUPS, LIMIT_LABELS, TEMPLATES, flatTree, linkSentences, readLimit, unitAndBelow, unitPath, unitTree } from '../teams-model.js';
import { templateSelect } from './teams-gallery-parts.js';
import { changeDialog, infoIcon, saveChange, switchRow } from './teams-parts.js';

const option = (value, text) => h('option', { value: String(value), text });
const idOf = (select) => (select.value ? Number(select.value) : null);

/** A list of units in the order of the chart, each with its path. except: ids to leave out. */
function unitSelect(ctx, { except = new Set(), none = '', value = '' } = {}) {
  const { units } = ctx.data;
  const select = h('select', null, none ? option('', none) : null,
    flatTree(unitTree(units)).filter((n) => !except.has(n.unit.id)).map((n) => option(n.unit.id, unitPath(units, n.unit.id))));
  select.value = String(value ?? '');
  return select;
}

function programSelect({ except = new Set(), none = '', value = '' } = {}) {
  const select = h('select', null, none ? option('', none) : null, programList().filter((p) => !except.has(p.id)).map((p) => option(p.id, p.name)));
  select.value = String(value ?? '');
  return select;
}

/** Radio buttons for who writes to whom in a unit. */
function templatePicker(value, onChange) {
  const name = nextId('template');
  let current = value;
  const node = h('fieldset', { class: 'org-templates' }, h('legend', { class: 'label', text: 'Who writes to whom' }), TEMPLATES.map((t) => {
    const input = h('input', { type: 'radio', name, value: t.id, checked: t.id === value });
    input.addEventListener('change', () => {
      current = t.id;
      onChange();
    });
    return h('label', { class: 'org-template' }, input, h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: t.label }), h('span', { class: 'hint', text: t.text })));
  }));
  return { node, get value() { return current; } };
}

/** onTeam(template id, parent id): the user wants a ready-made team instead of an empty unit. */
export function addUnitDialog(ctx, parentId, onDone, onTeam = null) {
  const name = h('input', { type: 'text', maxLength: 60, autocomplete: 'off' });
  const purpose = h('input', { type: 'text', maxLength: 400, autocomplete: 'off' });
  const parent = unitSelect(ctx, { none: 'Nothing (top level)', value: parentId });
  const manager = programSelect({ none: 'No manager' });
  const start = h('div', { hidden: true }); // filled when the list of teams is there; without it the dialog is as ever
  const rest = [field('Name', name), field('Purpose (optional)', purpose, { hint: 'What this unit is for. Programs with a link to it can read this.' }),
    field('Manager', manager, { hint: 'The program that hands out tasks.' })];
  let team = '';
  const dialog = changeDialog(ctx, {
    title: 'Add unit',
    confirmLabel: 'Add unit',
    body: h('div', { class: 'stack' }, start, rest[0], rest[1], h('div', { class: 'form-grid' }, field('Below', parent), rest[2])),
    changes: () => (name.value.trim() && !team ? [{ op: 'unit.add', name: name.value.trim(), purpose: purpose.value.trim(), parent_id: idOf(parent), manager_id: idOf(manager) }] : null),
    onSaved: (result) => onDone(result.created.unit_ids[0]),
  });
  for (const input of [name, purpose, parent, manager]) input.addEventListener('change', dialog.refresh);
  let timer = 0;
  name.addEventListener('input', () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(dialog.refresh, 250);
  });
  name.focus();
  if (onTeam) offerTeams();

  async function offerTeams() {
    let data;
    try {
      data = await api.get('/api/templates');
    } catch {
      return; // the gallery says what is wrong; an empty unit can be added all the same
    }
    if (data.problem || !data.teams?.length) return;
    const select = templateSelect(data, { none: 'An empty unit' });
    const go = button('Set up this team', { icon: 'chevron', cls: 'primary small', onClick: () => {
      dialog.close();
      onTeam(team, idOf(parent));
    } });
    const next = h('div', { class: 'team-card-actions', hidden: true }, go, h('span', { class: 'hint', text: 'Its programs, models and name come next.' }));
    select.addEventListener('change', () => {
      team = select.value;
      for (const part of rest) part.hidden = Boolean(team);
      next.hidden = !team;
      dialog.refresh();
    });
    replace(start, h('div', { class: 'stack' }, field('Start from a team', select), next));
    start.hidden = false;
  }
}

export function renameUnitDialog(ctx, id) {
  const unit = ctx.unit(id);
  const name = h('input', { type: 'text', maxLength: 60, value: unit.name, autocomplete: 'off' });
  const purpose = h('textarea', { rows: 3, maxLength: 400, value: unit.purpose || '' });
  const error = h('p', { class: 'field-error', role: 'alert' });
  const ok = button('Save', { cls: 'primary', type: 'submit' });
  const cancel = button('Cancel', { cls: 'ghost' });
  const form = h('form', { class: 'stack' }, field('Name', name), field('Purpose (optional)', purpose, { hint: 'What this unit is for. Programs with a link to it can read this.' }), error);
  const modal = openModal({ title: 'Name and purpose', cls: 'modal-sm', body: form, actions: [cancel, ok] });
  const save = async (e) => {
    e.preventDefault();
    if (!name.value.trim()) {
      error.textContent = 'A unit needs a name.';
      name.focus();
      return;
    }
    const saved = await busy(ok, () => saveChange(ctx, [{ op: 'unit.update', id, name: name.value.trim(), purpose: purpose.value.trim() }]));
    if (saved) modal.close();
  };
  form.addEventListener('submit', save);
  ok.addEventListener('click', save);
  cancel.addEventListener('click', () => modal.close());
  name.focus();
}

/** How long the manager of the unit may plan to use the GPU. Needs Use GPU on this computer. */
export async function gpuHoursDialog(ctx, id) {
  const { name } = ctx.unit(id);
  let gpu;
  let unit;
  try {
    const [doc, list] = await Promise.all([api.get('/api/gpu'), api.get('/api/gpu/units')]);
    gpu = doc;
    unit = list.units.find((u) => String(u.id) === String(id));
  } catch (err) {
    toastError(err, 'Not loaded');
    return;
  }
  const close = button('Cancel', { cls: 'ghost' });
  if (!unit || (gpu.state === 'unavailable' && !gpu.connected)) {
    const modal = openModal({ title: `GPU hours of ${name}`, cls: 'modal-sm', body: h('p', { class: 'modal-text', text: gpu.reason || 'Not available on this device.' }), actions: [close] });
    close.addEventListener('click', () => modal.close());
    return;
  }
  const input = h('input', { type: 'text', inputMode: 'decimal', autocomplete: 'off', placeholder: 'none', value: unit.hours == null ? '' : String(unit.hours) });
  const error = h('p', { class: 'field-error', role: 'alert' });
  const ok = button('Save', { cls: 'primary', type: 'submit' });
  const form = h('form', { class: 'stack', novalidate: true },
    field('Hours in 7 days', input, { hint: 'How long the manager of this unit can plan to use the GPU. Empty: not at all. You still approve each job.' }),
    h('p', { class: 'hint', text: unitLine(unit) }), error);
  const modal = openModal({ title: `GPU hours of ${name}`, cls: 'modal-sm', body: form, actions: [close, ok] });
  const save = async (e) => {
    e.preventDefault();
    const wanted = readHours(input.value);
    error.textContent = wanted.problem || '';
    if (wanted.problem) {
      input.focus();
      return;
    }
    try {
      await busy(ok, () => api.put(`/api/gpu/units/${id}`, { hours: wanted.hours }));
      toast(`GPU hours of ${name} saved.`, { kind: 'ok' });
      modal.close();
    } catch (err) {
      error.textContent = errorText(err);
    }
  };
  form.addEventListener('submit', save);
  ok.addEventListener('click', save);
  close.addEventListener('click', () => modal.close());
  input.focus();
}

export function managerDialog(ctx, id) {
  const unit = ctx.unit(id);
  const manager = programSelect({ none: 'No manager', value: unit.manager_id });
  const dialog = changeDialog(ctx, {
    title: `Manager of ${unit.name}`,
    body: field('Manager', manager, { hint: 'The manager oversees the members and the managers of the units directly below.' }),
    changes: () => (idOf(manager) === unit.manager_id ? null : [{ op: 'unit.update', id, manager_id: idOf(manager) }]),
  });
  manager.addEventListener('change', dialog.refresh);
  manager.focus();
}

export function templateDialog(ctx, id) {
  const unit = ctx.unit(id);
  const picker = templatePicker(unit.template, () => dialog.refresh());
  const dialog = changeDialog(ctx, {
    title: `Who writes to whom in ${unit.name}`,
    body: picker.node,
    changes: () => (picker.value === unit.template ? null : [{ op: 'unit.update', id, template: picker.value }]),
  });
}

export function moveUnitDialog(ctx, id, onDone) {
  const unit = ctx.unit(id);
  const parent = unitSelect(ctx, { except: unitAndBelow(ctx.data.units, id), none: 'Nothing (top level)', value: unit.parent_id });
  const dialog = changeDialog(ctx, {
    title: `Move ${unit.name} to…`,
    confirmLabel: 'Move',
    body: field('Below', parent, { hint: 'Everything below this unit moves with it.' }),
    changes: () => (idOf(parent) === unit.parent_id ? null : [{ op: 'unit.update', id, parent_id: idOf(parent) }]),
    onSaved: onDone,
  });
  parent.addEventListener('change', dialog.refresh);
  parent.focus();
}

export function deleteUnitDialog(ctx, id, onDone) {
  changeDialog(ctx, {
    title: `Delete ${ctx.unit(id).name}`,
    confirmLabel: 'Delete unit',
    danger: true,
    note: 'The programs in it are kept. Rules for this unit are deleted with it.',
    blocked: () => (ctx.data.units.some((u) => u.parent_id === id) ? 'There are units below this one. Move or delete those first.' : ''),
    changes: () => [{ op: 'unit.delete', id }],
    onSaved: onDone,
  });
}

/** Put a program in a unit: one of the two is fixed, the other is chosen. */
export function addProgramDialog(ctx, { unitId = null, programId = null }, onDone) {
  const program = programSelect({ except: new Set(unitId == null ? [] : ctx.unit(unitId).member_ids), none: 'Choose a program' });
  const unit = unitSelect(ctx, { none: 'Choose a unit' });
  const chosen = () => ({ unit_id: unitId ?? idOf(unit), program_id: programId ?? idOf(program) });
  const select = unitId == null ? unit : program;
  const dialog = changeDialog(ctx, {
    title: unitId == null ? `Add ${ctx.programName(programId)} to a unit` : `Add a program to ${ctx.unit(unitId).name}`,
    confirmLabel: 'Add',
    body: unitId == null ? field('Unit', unit) : field('Program', program),
    changes: () => (select.value ? [{ op: 'member.add', ...chosen() }] : null),
    onSaved: () => onDone(chosen().unit_id, chosen().program_id),
  });
  select.addEventListener('change', dialog.refresh);
  select.focus();
}

export function moveMemberDialog(ctx, unitId, programId, onDone) {
  const unit = unitSelect(ctx, { except: new Set([unitId]), none: 'Choose a unit' });
  const dialog = changeDialog(ctx, {
    title: `Move ${ctx.programName(programId)} to…`,
    confirmLabel: 'Move',
    body: field('Unit', unit),
    changes: () => (unit.value ? [{ op: 'member.remove', unit_id: unitId, program_id: programId }, { op: 'member.add', unit_id: idOf(unit), program_id: programId }] : null),
    onSaved: () => onDone(idOf(unit)),
  });
  unit.addEventListener('change', dialog.refresh);
  unit.focus();
}

export function removeMemberDialog(ctx, unitId, programId, onDone) {
  changeDialog(ctx, {
    title: `Remove ${ctx.programName(programId)} from ${ctx.unit(unitId).name}`,
    confirmLabel: 'Remove',
    danger: true,
    note: 'The program itself is kept.',
    changes: () => [{ op: 'member.remove', unit_id: unitId, program_id: programId }],
    onSaved: onDone,
  });
}

// --- the switch ---------------------------------------------------------------------------

/** What will be open, and the ways around it that the user has to know, before messages are switched on. */
export function switchOnDialog(ctx) {
  const content = h('div', { class: 'team-effects', role: 'status' }, h('p', { class: 'hint', text: 'Loading…' }));
  const problem = h('p', { class: 'field-error', role: 'alert' });
  const ok = button('Switch on', { cls: 'primary', disabled: true });
  const cancel = button('Cancel', { cls: 'ghost' });
  const modal = openModal({ title: 'Switch messages on', body: [content, problem], actions: [cancel, ok] });
  let shown = null; // the preview on screen
  let accepted = false;
  const ready = () => Boolean(shown) && (!shown.open_routes.length || accepted);

  async function load(said = '') {
    shown = null;
    ok.disabled = true;
    try {
      if (said) await ctx.reload();
      const ask = () => api.put('/api/teams/settings', { revision: ctx.data.revision, enabled: true, dry_run: true });
      shown = await ask().catch(async (err) => {
        if (err.data?.code !== 'stale_revision') throw err;
        await ctx.reload();
        return ask();
      });
    } catch (err) {
      replace(content);
      problem.textContent = errorText(err);
      return;
    }
    problem.textContent = said;
    const lines = linkSentences(shown.links, ctx.programName);
    const tick = h('input', { type: 'checkbox', checked: accepted });
    tick.addEventListener('change', () => {
      accepted = tick.checked;
      ok.disabled = !ready();
    });
    replace(content,
      h('div', { class: 'team-effect is-gained' }, h('h3', { text: 'Links that will be active' }),
        lines.length ? h('ul', { class: 'org-links' }, lines.map((text) => h('li', { text })))
          : h('p', { class: 'hint', text: 'None yet. Nobody can write to anybody until you put programs in units or add a rule.' })),
      shown.open_routes.length ? h('div', { class: 'team-effect' }, h('h3', { text: 'What this switch does not control' }),
        h('p', { class: 'hint', text: 'Programs can still reach each other in these ways, whatever the rules for messages say:' }),
        h('dl', { class: 'org-routes' }, shown.open_routes.map((r) => h('div', null, h('dt', { text: r.title }), h('dd', { text: r.text })))),
        switchRow(tick, {
          box: true,
          title: 'I know that programs can still reach each other in these ways',
          info: 'Units and rules decide about messages only. Ticking this changes nothing for the programs. It is written to the audit log, so that it is clear you knew about it.',
        })) : null);
    ok.disabled = !ready();
  }

  ok.addEventListener('click', async () => {
    let on = false;
    await busy(ok, async () => {
      try {
        await api.put('/api/teams/settings', { revision: shown.revision, enabled: true, accept_open_routes: accepted });
        on = true;
        await ctx.reload().catch(() => {});
      } catch (err) {
        if (err.data?.code === 'stale_revision') await load('The organisation has changed meanwhile. These are the links now.');
        else problem.textContent = errorText(err);
      }
    });
    if (on) {
      modal.close();
      toast('Messages between programs are on.', { kind: 'ok' });
    } else {
      ok.disabled = !ready();
    }
  });
  cancel.addEventListener('click', () => modal.close());
  load();
}

export async function switchOffDialog(ctx) {
  const yes = await confirmDialog({
    title: 'Switch messages off',
    message: 'Stop all messages between programs?',
    detail: 'Nothing more is sent or delivered, and no run is started. A run that is going on finishes. Your units and rules stay, and messages that wait are kept until they expire.',
    confirmLabel: 'Switch off',
  });
  if (!yes) return;
  try {
    await api.put('/api/teams/settings', { enabled: false });
    toast('Messages between programs are off.', { kind: 'ok' });
  } catch (err) {
    toastError(err, 'Not switched off');
  }
  ctx.reload().catch(() => {});
}

// --- limits -------------------------------------------------------------------------------

export function limitsDialog(ctx) {
  const error = h('p', { class: 'field-error', role: 'alert' });
  const inputs = new Map();
  const groups = LIMIT_GROUPS.map((group) => h('fieldset', { class: 'org-limits' }, h('legend', { class: 'label', text: group.label }), group.names.filter((n) => ctx.data.limits[n]).map((name) => {
    const limit = ctx.data.limits[name];
    const words = LIMIT_LABELS[name];
    const input = h('input', { type: 'number', min: limit.min, max: limit.max, step: 1, value: String(limit.value), id: `limit-${name}` });
    inputs.set(name, input);
    const info = infoIcon(words.label, `${words.hint} Between ${limit.min} and ${limit.max}; the default is ${limit.default}.`);
    return h('div', { class: 'info-block' },
      h('div', { class: 'org-limit' }, h('label', { for: input.id, text: words.label }), input, info.btn), info.text);
  })));
  const defaults = button('Back to the defaults', { icon: 'reset', cls: 'ghost', onClick: () => {
    for (const [name, input] of inputs) input.value = String(ctx.data.limits[name].default);
  } });
  const ok = button('Save', { cls: 'primary' });
  const cancel = button('Cancel', { cls: 'ghost' });
  const modal = openModal({ title: 'Limits', body: [h('div', { class: 'stack' }, groups), error], actions: [defaults, h('span', { class: 'spacer' }), cancel, ok] });

  async function save() {
    const limits = {};
    for (const [name, input] of inputs) {
      const limit = ctx.data.limits[name];
      const value = readLimit(input.value, limit);
      if (value === null) {
        error.textContent = `${LIMIT_LABELS[name].label}: enter a whole number between ${limit.min} and ${limit.max}.`;
        input.focus();
        return;
      }
      // null puts a limit back to its default, also when a later version has another one.
      if (value !== limit.value) limits[name] = value === limit.default ? null : value;
    }
    if (Object.keys(limits).length) {
      try {
        await api.put('/api/teams/settings', { revision: ctx.data.revision, limits });
      } catch (err) {
        error.textContent = errorText(err);
        // What was typed stays; the next press saves on top of what is there now.
        if (err.data?.code === 'stale_revision') await ctx.reload().catch(() => {});
        return;
      }
      toast('Limits saved.', { kind: 'ok' });
      await ctx.reload().catch(() => {});
    }
    modal.close();
  }
  ok.addEventListener('click', () => busy(ok, save));
  cancel.addEventListener('click', () => modal.close());
}
