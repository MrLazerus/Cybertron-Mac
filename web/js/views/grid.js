// Grid view: a tile per program with a live thumbnail (SPEC §5 "Grid view").
// Thumbnails come from /api/programs/{id}/screenshot and refresh every 3 s while the view is
// visible; each new frame is preloaded off-screen so tiles never flash.

import { imageUrl } from '../api.js';
import { add, h, button, icon, clear, statusLabel, statusClass, relTime, truncate, setBlobImage } from '../dom.js';
import { avatar } from '../avatars.js';
import { state, scope, programList, pendingApprovals } from '../store.js';

const REFRESH_MS = 3000;

export function mountGrid(container, ctx) {
  const subs = scope();
  const tiles = new Map(); // program id → {node, img, veil, parts, loading, fails}
  const wrap = h('div', { class: 'grid-tiles' });
  const summary = h('p', { class: 'grid-summary muted' });
  const root = h('section', { class: 'grid-view scroll-view' },
    h('header', { class: 'grid-head' },
      h('div', null, h('h1', { text: 'The Grid' }), summary),
      button('New program', { icon: 'plus', cls: 'primary', onClick: ctx.newProgram })),
    wrap);
  add(container, root);
  document.title = 'Grid · CYBERTRON';

  function makeTile(program) {
    const img = h('img', { class: 'tile-img', alt: '', hidden: true });
    const veil = h('div', { class: 'tile-veil' });
    const name = h('span', { class: 'tile-name' });
    const role = h('span', { class: 'tile-role' });
    const status = h('span', { class: 'tile-status' }, h('span', { class: 'dot' }), h('span', { class: 'tile-status-text' }));
    const activity = h('p', { class: 'tile-activity' });
    const badge = h('span', { class: 'count', hidden: true });
    const avatarSlot = h('span', { class: 'tile-avatar' });
    const node = h('a', { class: 'tile', href: `#/program/${program.id}/chat` },
      h('div', { class: 'tile-screen' }, img, veil),
      h('div', { class: 'tile-info' },
        avatarSlot,
        h('div', { class: 'tile-text' }, h('div', { class: 'tile-line' }, name, badge), role),
        status),
      activity);
    return { node, img, veil, name, role, status, activity, badge, avatarSlot, loading: false, fails: 0, shown: false };
  }

  function veilFor(tile, program) {
    clear(tile.veil);
    const running = program.desktop === 'running';
    if (running && tile.shown) {
      tile.veil.hidden = true;
      return;
    }
    tile.veil.hidden = false;
    if (program.desktop === 'starting' || (running && tile.fails < 3)) {
      add(tile.veil, h('div', { class: 'spinner small' }), h('span', { text: running ? 'Acquiring signal' : 'Booting' }));
    } else if (running) {
      add(tile.veil, icon('monitor'), h('span', { text: 'No signal' }));
    } else {
      add(tile.veil, icon(program.desktop === 'failed' ? 'warn' : 'power'),
        h('span', { text: program.desktop === 'failed' ? 'Desktop failed' : 'Desktop stopped' }));
    }
  }

  function updateTile(program) {
    const tile = tiles.get(program.id);
    if (!tile) return;
    tile.node.className = `tile c-${program.color || 'cyan'} ${statusClass(program.status)}`;
    tile.node.setAttribute('aria-label', `${program.name}, ${statusLabel(program.status)}`);
    add(clear(tile.avatarSlot), avatar(program, 'sm'));
    tile.name.textContent = program.name;
    tile.role.textContent = program.role || '';
    tile.status.querySelector('.tile-status-text').textContent = statusLabel(program.status);
    const pending = pendingApprovals(program.id).length;
    tile.badge.hidden = !pending;
    tile.badge.textContent = String(pending);
    tile.activity.textContent = program.status_detail
      || (program.last_message ? truncate(program.last_message, 120) : 'No activity yet')
      + (program.last_activity_at && !program.status_detail ? ` · ${relTime(program.last_activity_at)}` : '');
    if (program.desktop !== 'running') {
      tile.shown = false;
      tile.img.hidden = true;
      tile.img.removeAttribute('src');
    }
    veilFor(tile, program);
  }

  function render() {
    const programs = programList();
    const seen = new Set();
    for (const program of programs) {
      seen.add(program.id);
      if (!tiles.has(program.id)) {
        const tile = makeTile(program);
        tiles.set(program.id, tile);
        add(wrap, tile.node);
      }
      updateTile(program);
    }
    for (const [id, tile] of tiles) {
      if (!seen.has(id)) {
        tile.node.remove();
        tiles.delete(id);
      }
    }
    // Same order as the sidebar (programList). A tile moves only when out of place: moving a node
    // restarts its animations.
    programs.forEach((program, index) => {
      const node = tiles.get(program.id).node;
      if (wrap.children[index] !== node) wrap.insertBefore(node, wrap.children[index] || null);
    });
    wrap.querySelector('.state-block')?.remove();
    if (!programs.length) {
      add(wrap, h('div', { class: 'state-block' }, icon('grid', 'big'),
        h('h2', { text: state.ready ? 'The grid is empty' : 'Contacting the grid…' }),
        state.ready ? h('p', { class: 'muted', text: 'Create a program to give an AI its own Linux desktop, browser and terminal.' }) : null,
        state.ready ? button('New program', { icon: 'plus', cls: 'primary', onClick: ctx.newProgram }) : null));
    }
    const active = programs.filter((b) => b.status === 'working').length;
    const waiting = programs.filter((b) => b.status === 'waiting_user' || b.status === 'waiting_approval').length;
    summary.textContent = programs.length
      ? `${programs.length} program${programs.length === 1 ? '' : 's'} · ${active} working · ${waiting} waiting for user`
      : '';
  }

  function refreshShots() {
    if (document.hidden) return;
    for (const program of programList()) {
      const tile = tiles.get(program.id);
      if (!tile || tile.loading || program.desktop !== 'running') continue;
      tile.loading = true;
      // Fetched with the session key and shown as a blob: URL (an <img src> cannot send it).
      imageUrl(`/api/programs/${program.id}/screenshot?t=${Date.now()}`).then((src) => {
        tile.loading = false;
        if (tiles.get(program.id) !== tile) {
          URL.revokeObjectURL(src);
          return;
        }
        tile.fails = 0;
        tile.shown = true;
        setBlobImage(tile.img, src);
        tile.img.hidden = false;
        tile.veil.hidden = true;
      }, () => {
        tile.loading = false;
        tile.fails += 1;
        if (tile.fails >= 3) {
          tile.shown = false;
          tile.img.hidden = true;
        }
        const now = state.programs.get(program.id);
        if (now && tiles.get(program.id) === tile) veilFor(tile, now);
      });
    }
  }

  subs.on('programs', render);
  subs.on('program', (program) => {
    if (tiles.has(program.id)) updateTile(program);
    else render();
  });
  subs.on('approvals', render);
  const onVisible = () => {
    if (!document.hidden) refreshShots();
  };
  document.addEventListener('visibilitychange', onVisible);
  render();
  refreshShots();
  const timer = window.setInterval(refreshShots, REFRESH_MS);

  return {
    destroy() {
      subs.dispose();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
      for (const tile of tiles.values()) setBlobImage(tile.img, null);
      tiles.clear();
      root.remove();
    },
  };
}
