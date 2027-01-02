// Sidebar: search + program list + NEW PROGRAM (SPEC §5 layout).
// The user reorders the list by dragging a program, or with Alt+ArrowUp / Alt+ArrowDown on a
// focused one (announced to screen readers); both are off while the search filter is active.
// The order is saved by reorder.js (optimistic, rolled back when the save fails).

import { add, h, button, icon, clear, replace, relTime, statusLabel, statusClass, truncate } from '../dom.js';
import { avatar } from '../avatars.js';
import { state, on, programList, pendingApprovals } from '../store.js';
import { dropTarget, movedOrder, saveOrder } from '../reorder.js';
import { toastError } from '../modal.js';

const MOVE_HINT = 'Drag, or press Alt+Up or Alt+Down, to move this program in the list.';
const FILTER_HINT = 'Clear the search to reorder programs.';
const DRAG_TYPE = 'application/x-cybertron-program';

export function initSidebar(root, { newProgram, addTeam }) {
  const search = h('input', {
    type: 'search', class: 'side-search-input', placeholder: 'Search programs', 'aria-label': 'Search programs',
    autocomplete: 'off', spellcheck: false,
  });
  const list = h('ul', { class: 'program-list', 'aria-label': 'Programs' });
  // Screen-reader text: how to move a program (referenced by every row), and what just moved.
  const hint = h('span', { id: 'program-move-hint', class: 'sr-only', text: MOVE_HINT });
  const announcer = h('div', { class: 'sr-only', role: 'status', 'aria-live': 'polite' });
  const empty = h('div', { class: 'side-empty', hidden: true });
  const count = h('span', { class: 'side-count', text: '' });
  // The titles are the names of the buttons on a narrow window, where only the icons show.
  const addBtn = button('New program', { icon: 'plus', cls: 'primary block', title: 'New program', onClick: newProgram });
  const teamBtn = button('Add a team', { icon: 'team', cls: 'block', title: 'Add a team', onClick: addTeam });

  add(root, 
    h('div', { class: 'side-search' }, icon('search'), search),
    h('div', { class: 'side-heading' }, h('span', { class: 'label', text: 'Programs' }), count),
    h('nav', { class: 'side-scroll', 'aria-label': 'Programs' }, list, empty),
    h('div', { class: 'side-foot' }, addBtn, teamBtn),
    hint, announcer);

  let scheduled = false;
  const rows = new Map(); // program id → {li, link, avatarSlot, avatarKey, dot, name, time, preview, status, count}
  let emptyKind = '';
  let filtered = false; // the search filter is active: no reordering
  // The drag in progress: {id, li}; null when none. While set, render() is deferred (moving
  // rows under the pointer would cancel the drag or drop it in the wrong place).
  let drag = null;
  let dropMark = null; // {li, after}: where the drop indicator is shown

  // Rows are created once and patched in place. Replacing a row's nodes on every program.updated
  // (several a second while a program works) swallowed clicks that straddled an update and
  // restarted the tracer / status-dot animations; so nothing below writes to the DOM unless
  // the value really changed.
  const setText = (node, value) => {
    if (node.textContent !== value) node.textContent = value;
  };
  const setAttr = (node, name, value) => {
    if (value == null) {
      if (node.hasAttribute(name)) node.removeAttribute(name);
    } else if (node.getAttribute(name) !== value) {
      node.setAttribute(name, value);
    }
  };

  function createRow(program) {
    const row = {
      avatarSlot: h('span', { class: 'program-avatar-slot' }),
      avatarKey: '',
      dot: h('span', { class: 'status-dot' }),
      name: h('span', { class: 'program-name' }),
      time: h('span', { class: 'program-time' }),
      preview: h('span', { class: 'program-preview' }),
      status: h('span', { class: 'program-status' }),
      count: h('span', { class: 'count', hidden: true }),
    };
    row.link = h('a', {
      class: 'program-item', dataset: { id: String(program.id) },
      'aria-describedby': 'program-move-hint', 'aria-keyshortcuts': 'Alt+ArrowUp Alt+ArrowDown',
    },
      h('span', { class: 'program-avatar' }, row.avatarSlot, row.dot),
      h('span', { class: 'program-main' },
        h('span', { class: 'program-row' }, row.name, row.time),
        row.preview,
        h('span', { class: 'program-row' }, row.status, row.count)));
    row.li = h('li', { dataset: { id: String(program.id) } }, row.link);
    return row;
  }

  function patchRow(row, program) {
    const active = state.route.view === 'program' && state.route.programId === program.id;
    const pending = pendingApprovals(program.id).length;
    const detail = program.status === 'working' && program.status_detail ? ` · ${program.status_detail}` : '';
    const cls = ['program-item', `c-${program.color || 'cyan'}`, statusClass(program.status), active ? 'is-active' : ''].filter(Boolean).join(' ');
    if (row.link.className !== cls) row.link.className = cls;
    setAttr(row.link, 'href', `#/program/${program.id}/${active ? state.route.tab : 'chat'}`);
    setAttr(row.link, 'aria-current', active ? 'page' : null);
    const avatarKey = `${program.name}\n${program.color}\n${program.avatar_version || ''}`;
    if (row.avatarKey !== avatarKey) {
      row.avatarKey = avatarKey;
      replace(row.avatarSlot, avatar(program));
    }
    setAttr(row.dot, 'title', statusLabel(program.status));
    setText(row.name, program.name || '');
    setText(row.time, relTime(program.last_activity_at) || '');
    setText(row.preview, truncate(program.last_message || program.role || 'No messages yet', 90));
    setText(row.status, `${statusLabel(program.status)}${detail}`);
    setAttr(row.link, 'draggable', filtered ? 'false' : 'true');
    setAttr(row.link, 'title', filtered ? FILTER_HINT : null);
    if (row.count.hidden !== !pending) row.count.hidden = !pending;
    setText(row.count, pending ? String(pending) : '');
    setAttr(row.count, 'title', pending ? `${pending} pending approval${pending === 1 ? '' : 's'}` : null);
  }

  function renderEmpty(kind) {
    if (empty.hidden !== !kind) empty.hidden = !kind;
    if (kind === emptyKind) return; // same state: keep its nodes (and the Clear search button)
    emptyKind = kind;
    clear(empty);
    if (kind === 'loading') {
      add(empty, h('div', { class: 'spinner small' }), h('p', { class: 'empty', text: 'Contacting the grid…' }));
    } else if (kind === 'none') {
      add(empty, h('p', { class: 'empty', text: 'No programs yet' }),
        h('p', { class: 'hint', text: 'A program is an AI worker with its own Linux desktop, browser and terminal.' }));
    } else if (kind === 'nomatch') {
      add(empty, h('p', { class: 'empty', text: 'No match' }),
        button('Clear search', { cls: 'ghost small', onClick: () => {
          search.value = '';
          render();
          search.focus();
        } }));
    }
  }

  function render() {
    scheduled = false;
    if (drag) return; // dragend renders
    const query = search.value.trim().toLowerCase();
    filtered = Boolean(query);
    setText(hint, filtered ? FILTER_HINT : MOVE_HINT);
    const all = programList();
    const shown = query
      ? all.filter((b) => `${b.name} ${b.role} ${b.slug}`.toLowerCase().includes(query))
      : all;
    // Moving a row takes the focus off its link; give it back (keyboard moves, other tabs).
    const focused = list.contains(document.activeElement) ? document.activeElement : null;
    const keep = new Set(shown.map((b) => b.id));
    for (const [id, row] of rows) {
      if (keep.has(id)) continue;
      row.li.remove();
      rows.delete(id);
    }
    shown.forEach((program, index) => {
      let row = rows.get(program.id);
      if (!row) {
        row = createRow(program);
        rows.set(program.id, row);
      }
      patchRow(row, program);
      // Move a row only when it is out of place: moving a node restarts its animations too.
      if (list.children[index] !== row.li) list.insertBefore(row.li, list.children[index] || null);
    });
    if (focused && focused.isConnected && document.activeElement !== focused) focused.focus();
    setText(count, all.length ? String(all.length) : '');
    renderEmpty(shown.length ? '' : !state.ready ? 'loading' : !all.length ? 'none' : 'nomatch');
  }

  function schedule() {
    if (scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(render);
  }

  search.addEventListener('input', render);
  search.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && search.value) {
      search.value = '';
      render();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      list.querySelector('a')?.focus();
    }
  });
  // -- reordering --------------------------------------------------------------------------
  const say = (text) => {
    // Cleared first so the same sentence twice in a row is announced twice.
    announcer.textContent = '';
    window.setTimeout(() => { announcer.textContent = text; }, 50);
  };
  const nameOf = (id) => state.programs.get(id)?.name || 'Program';

  function move(id, to) {
    const order = movedOrder(id, to);
    if (!order) return false;
    saveOrder(order, {
      onError: (err) => {
        toastError(err, 'Could not save the order of the programs');
        say(`Order not saved. ${nameOf(id)} is back in its place.`);
      },
    });
    say(`${nameOf(id)} moved to position ${order.indexOf(id) + 1} of ${order.length}.`);
    return true;
  }

  function moveByKey(link, delta) {
    const id = Number(link.dataset.id);
    if (filtered) {
      say(FILTER_HINT);
      return;
    }
    const order = programList().map((b) => b.id);
    const from = order.indexOf(id);
    if (from === -1) return;
    if (!move(id, from + delta)) say(`${nameOf(id)} is already ${delta < 0 ? 'first' : 'last'}.`);
    // Rows move on the next frame; render() keeps the focus on this link.
  }

  function clearMark() {
    if (!dropMark) return;
    dropMark.li.classList.remove('drop-before', 'drop-after');
    dropMark = null;
  }

  function setMark(li, after) {
    if (dropMark && dropMark.li === li && dropMark.after === after) return;
    clearMark();
    li.classList.add(after ? 'drop-after' : 'drop-before');
    dropMark = { li, after };
  }

  function endDrag() {
    if (!drag) return;
    drag.li.classList.remove('is-dragging');
    list.classList.remove('is-sorting');
    drag = null;
    clearMark();
    schedule();
  }

  list.addEventListener('dragstart', (e) => {
    const link = e.target.closest?.('a.program-item');
    if (!link || filtered || !e.dataTransfer) {
      if (link) e.preventDefault(); // a filtered list is not reorderable
      return;
    }
    drag = { id: Number(link.dataset.id), li: link.parentElement };
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData(DRAG_TYPE, String(drag.id));
    drag.li.classList.add('is-dragging');
    list.classList.add('is-sorting');
  });

  // The row the drop goes next to, from the pointer's height (reorder.dropTarget): a gap
  // between two rows or the padding above the first row is not "the end of the list".
  function dropSpot(e) {
    const rowsNow = Array.from(list.children);
    const spot = dropTarget(rowsNow.map((li) => li.getBoundingClientRect()), e.clientY);
    return spot ? { li: rowsNow[spot.index], after: spot.after } : null;
  }

  const sideScroll = list.parentElement;
  sideScroll.addEventListener('dragover', (e) => {
    if (!drag) return; // files or text from elsewhere: not ours
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    const spot = dropSpot(e);
    if (!spot) return;
    if (spot.li === drag.li) clearMark();
    else setMark(spot.li, spot.after);
  });
  sideScroll.addEventListener('dragleave', (e) => {
    if (drag && !sideScroll.contains(e.relatedTarget)) clearMark();
  });
  sideScroll.addEventListener('drop', (e) => {
    if (!drag) return;
    e.preventDefault();
    const id = drag.id;
    const mark = dropMark;
    endDrag();
    if (!mark) return;
    const order = programList().map((b) => b.id).filter((x) => x !== id);
    const target = order.indexOf(Number(mark.li.dataset.id));
    if (target === -1) return; // that program is gone meanwhile
    // An index in the list without the dragged row is its final index (see movedOrder).
    move(id, target + (mark.after ? 1 : 0));
  });
  list.addEventListener('dragend', endDrag);

  list.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    const links = Array.from(list.querySelectorAll('a'));
    const index = links.indexOf(document.activeElement);
    if (index === -1) return;
    e.preventDefault();
    if (e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
      moveByKey(document.activeElement, e.key === 'ArrowDown' ? 1 : -1);
      return;
    }
    const next = links[index + (e.key === 'ArrowDown' ? 1 : -1)];
    if (next) next.focus();
    else if (e.key === 'ArrowUp') search.focus();
  });

  on('programs', schedule);
  on('program', schedule);
  on('route', schedule);
  on('approvals', schedule);
  // Relative times ("3m") drift; refresh them once a minute.
  window.setInterval(schedule, 60000);
  render();
}
