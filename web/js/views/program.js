// Centre column for one program: header (avatar, name, role, status) + tabs + the tab's view.

import { add, h, button, icon, replace, statusLabel, setStatusClass } from '../dom.js';
import { avatar } from '../avatars.js';
import { getProgram, scope, pendingApprovals } from '../store.js';
import { toast } from '../modal.js';
import { mountChat } from './chat.js';
import { mountBrain } from './brain.js';
import { mountResources } from './resources.js';
import { mountRoutines } from './routines.js';
import { mountFiles } from './files.js';
import { mountCode } from './code.js';
import { mountProgramSettings } from './programsettings.js';
import { mountProgramTimeline } from '../admin/recorder.js';
import { mountProgramSnapshots } from '../admin/snapshots.js';

export const TABS = [
  { id: 'chat', label: 'Chat', mount: mountChat },
  { id: 'brain', label: 'Brain', mount: mountBrain },
  { id: 'resources', label: 'Resources', mount: mountResources },
  { id: 'routines', label: 'Routines', mount: mountRoutines },
  { id: 'files', label: 'Files', mount: mountFiles },
  { id: 'code', label: 'Code', mount: mountCode },
  { id: 'timeline', label: 'Timeline', mount: mountProgramTimeline },
  { id: 'snapshots', label: 'Snapshots', mount: mountProgramSnapshots },
  { id: 'settings', label: 'Settings', mount: mountProgramSettings },
];

export const isTab = (id) => TABS.some((t) => t.id === id);

/**
 * Mount the program view. ctx: {pane: computer pane api, navigate(route), openSettings(tab)}.
 * Returns {setTab(id), canLeave(), destroy()}.
 */
export function mountProgram(container, programId, tab, ctx) {
  const subs = scope();
  const id = Number(programId);
  let current = null; // {id, view}

  const avatarSlot = h('span', { class: 'head-avatar' });
  const nameEl = h('h1', { class: 'head-name' });
  const roleEl = h('p', { class: 'head-role' });
  const chip = h('span', { class: 'chip-status' }, h('span', { class: 'dot' }), h('span', { class: 'chip-label' }));
  const detailEl = h('span', { class: 'head-detail' });
  // Operator warnings from the grid (program.alerts): browser without sandbox, firewall rules gone.
  const alertEl = h('button', { type: 'button', class: 'head-alert', hidden: true }, icon('warn'), h('span', { class: 'head-alert-label' }));
  alertEl.addEventListener('click', () => {
    const alerts = getProgram(id)?.alerts || [];
    if (alerts.length) toast(alerts.join('\n\n'), { kind: 'error', timeout: 20000 });
  });
  const paneBtn = button('Computer', { icon: 'monitor', cls: 'ghost pane-toggle', onClick: () => ctx.pane.toggle() });
  paneBtn.setAttribute('aria-pressed', 'false');

  const tabLinks = new Map();
  const tablist = h('nav', { class: 'tabs', 'aria-label': 'Program sections' },
    TABS.map((t) => {
      const link = h('a', { class: 'tab', href: `#/program/${id}/${t.id}`, dataset: { tab: t.id } },
        h('span', { text: t.label }));
      tabLinks.set(t.id, link);
      return link;
    }));
  const body = h('div', { class: 'tab-body' });
  const root = h('div', { class: 'program-view' },
    h('header', { class: 'program-head' },
      avatarSlot,
      h('div', { class: 'head-text' }, h('div', { class: 'head-line' }, nameEl, chip, alertEl), roleEl),
      detailEl,
      paneBtn),
    tablist, body);
  add(container, root);

  function refreshHead() {
    const program = getProgram(id);
    if (!program) return;
    replace(avatarSlot, avatar(program, 'lg'));
    nameEl.textContent = program.name;
    roleEl.textContent = program.role || 'No role set';
    setStatusClass(chip, program.status);
    chip.querySelector('.chip-label').textContent = statusLabel(program.status);
    chip.title = program.status_detail || '';
    detailEl.textContent = program.status_detail || '';
    setStatusClass(root, program.status);
    const alerts = Array.isArray(program.alerts) ? program.alerts : [];
    alertEl.hidden = !alerts.length;
    alertEl.title = alerts.join('\n\n');
    alertEl.setAttribute('aria-label', alerts.length ? `Security warning: ${alerts.join(' ')}` : 'No warnings');
    alertEl.querySelector('.head-alert-label').textContent = alerts.length > 1 ? `${alerts.length} warnings` : 'Warning';
    document.title = `${program.name} · CYBERTRON`;
    // Each card is counted on the tab that shows it.
    const pending = pendingApprovals(id);
    const inCode = pending.filter((approval) => approval.code).length;
    for (const [tabId, count] of [['chat', pending.length - inCode], ['code', inCode]]) {
      const link = tabLinks.get(tabId);
      link.querySelector('.count')?.remove();
      if (count) add(link, h('span', { class: 'count', text: String(count) }));
    }
  }

  function setTab(next) {
    const tabId = isTab(next) ? next : 'chat';
    if (current && current.id === tabId) return;
    if (current) current.view.destroy();
    for (const [key, link] of tabLinks) {
      const active = key === tabId;
      link.classList.toggle('is-active', active);
      if (active) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    // The strip scrolls sideways when it cannot fit: a deep link must show its own tab.
    tabLinks.get(tabId).scrollIntoView({ block: 'nearest', inline: 'nearest' });
    const def = TABS.find((t) => t.id === tabId);
    body.className = `tab-body tab-${tabId}`;
    let view;
    try {
      view = def.mount(body, id, ctx);
    } catch (err) {
      console.error(`tab ${tabId} failed to mount`, err);
      replace(body, h('div', { class: 'state-block is-error' }, icon('warn', 'big'),
        h('p', { class: 'error-text', text: 'This section failed to load.' })));
      view = { destroy() { replace(body); } };
    }
    current = { id: tabId, view };
  }

  subs.on('program', (program) => {
    if (program.id === id) refreshHead();
  });
  subs.on('approvals', refreshHead);
  subs.on('pane', ({ open }) => {
    paneBtn.setAttribute('aria-pressed', String(open));
    paneBtn.classList.toggle('is-on', open);
    paneBtn.title = open ? 'Hide the computer pane' : 'Show the computer pane';
  });

  refreshHead();
  const paneOpen = ctx.pane.isOpen();
  paneBtn.setAttribute('aria-pressed', String(paneOpen));
  paneBtn.classList.toggle('is-on', paneOpen);
  setTab(tab);

  return {
    setTab,
    /** false (or a Promise of false) when the open tab has unsaved work the user wants to keep. */
    canLeave() {
      return current && current.view.canLeave ? current.view.canLeave() : true;
    },
    destroy() {
      subs.dispose();
      if (current) current.view.destroy();
      root.remove();
    },
  };
}
