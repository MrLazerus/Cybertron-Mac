// The Code tab's files: the tree, the list of what a session changed, and the viewer.

import { api, errorText, withQuery } from './api.js';
import { add, bytes, button, clear, debounce, h, icon, replace } from './dom.js';
import { CHANGE_LABEL, baseName, diffTotals, folderName, joinPath, parents, shownPath, sortEntries } from './code-model.js';
import { diffView } from './code-view.js';

const MARK = { added: 'N', changed: 'C', deleted: 'D' };
const MAX_ENTRIES = 1000; // of one folder

function segButton(label, onClick) {
  return h('button', { type: 'button', 'aria-pressed': 'false', text: label, onClick });
}

function choose(buttons, active) {
  for (const [name, btn] of Object.entries(buttons)) {
    btn.classList.toggle('is-on', name === active);
    btn.setAttribute('aria-pressed', String(name === active));
  }
}

/** Put new rows in; the keyboard focus stays on the row of the same file or folder. */
function keepFocus(box, draw) {
  const active = document.activeElement;
  const kind = active && box.contains(active) ? ['path', 'folder'].find((k) => active.dataset[k] !== undefined) : null;
  const value = kind && active.dataset[kind];
  draw();
  if (kind) Array.from(box.querySelectorAll(`[data-${kind}]`)).find((row) => row.dataset[kind] === value)?.focus({ preventScroll: true });
}

/**
 * ctx: {programId, session() → session or null}. Returns {root, showSession(), setChanges(list), open(path, view), refresh(), destroy()}.
 * All paths are relative to the program's home folder.
 */
export function createFiles(ctx) {
  const base = `/api/programs/${ctx.programId}`;
  const open = new Set(); // folders that are unfolded
  let loaded = new Map(); // folder -> its entries, for the unfolded ones
  let changes = [];
  let status = new Map();
  let wide = false; // the whole home folder instead of the project
  let side = 'tree';
  let shown = null; // {path, view}
  let turn = 0; // of the viewer: a late answer for another file is dropped
  let treeTurn = 0;
  let home = '';
  let gone = false;

  const folder = () => ctx.session()?.folder || '.';
  const root = () => (wide ? '.' : folder());

  // --- elements ---------------------------------------------------------------------------
  const sideTabs = { tree: segButton('Files', () => showSide('tree')), changes: segButton('Changes', () => showSide('changes')) };
  const homeBtn = button('Show the whole home folder', { icon: 'folder', iconOnly: true, cls: 'ghost small', onClick: () => {
    wide = !wide;
    renderTree();
  } });
  const refreshBtn = button('Refresh the files', { icon: 'restart', iconOnly: true, cls: 'ghost small', onClick: () => refresh() });
  const where = h('p', { class: 'code-where' });
  const tree = h('div', { class: 'code-tree' });
  const changeList = h('div', { class: 'code-tree', hidden: true });
  const sideEl = h('section', { class: 'code-side', 'aria-label': 'Files of the project' },
    h('header', { class: 'code-side-head' }, h('div', { class: 'seg seg-sm', role: 'group', 'aria-label': 'What to list' }, Object.values(sideTabs)),
      h('span', { class: 'spacer' }), homeBtn, refreshBtn),
    where, tree, changeList);

  const viewTitle = h('h2', { class: 'code-file-name' });
  const viewInfo = h('span', { class: 'muted small' });
  const viewTabs = { file: segButton('File', () => show(shown.path, 'file')), diff: segButton('Changes', () => show(shown.path, 'diff')) };
  const viewSeg = h('div', { class: 'seg seg-sm', role: 'group', 'aria-label': 'What to show of this file', hidden: true }, Object.values(viewTabs));
  const viewHead = h('header', { class: 'code-view-head', hidden: true }, viewTitle, viewInfo, h('span', { class: 'spacer' }), viewSeg,
    button('Close this file', { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => closeFile() }));
  const viewBody = h('div', { class: 'code-view-body' });
  const viewEl = h('section', { class: 'code-viewer', 'aria-label': 'File viewer' }, viewHead, viewBody);

  // --- the tree ----------------------------------------------------------------------------
  const listFolder = async (path) => {
    const full = path === '.' ? home : home ? `${home}/${path}` : path;
    const res = await api.get(withQuery(`${base}/files`, { path: full }));
    if (typeof res?.home === 'string' && res.home) home = res.home.replace(/\/+$/, '');
    return sortEntries(res?.entries);
  };

  function row(label, { iconName, level, onClick, mark = null, expanded = null, title = '' }) {
    return h('button', {
      type: 'button', class: ['code-row', `lv-${Math.min(level, 8)}`], onClick, title: title || label,
      'aria-expanded': expanded == null ? null : String(expanded),
    }, expanded == null ? null : icon('chevron', 'code-fold'), icon(iconName), h('span', { class: 'code-row-name', text: label }),
    mark ? h('span', { class: `code-mark is-${mark}` }, h('span', { 'aria-hidden': 'true', text: MARK[mark] }), h('span', { class: 'sr-only', text: CHANGE_LABEL[mark] })) : null);
  }

  function renderEntries(entries, dir, level, mine) {
    const list = h('ul', null);
    for (const entry of entries.slice(0, MAX_ENTRIES)) {
      const path = joinPath(dir, entry.name);
      const item = h('li', null);
      if (entry.type === 'dir') {
        const inside = h('div', { hidden: true });
        let filled = false; // or being filled; a failure is tried again the next time
        const btn = row(entry.name, { iconName: 'folder', level, expanded: open.has(path), onClick: () => {
          if (open.has(path)) open.delete(path);
          else open.add(path);
          unfold();
        } });
        btn.dataset.folder = path;
        const unfold = async () => {
          const on = open.has(path);
          btn.setAttribute('aria-expanded', String(on));
          inside.hidden = !on;
          if (!on || filled) return;
          filled = true;
          const fill = (children) => {
            replace(inside, children.length ? renderEntries(children, path, level + 1, mine) : h('p', { class: 'hint code-note', text: 'Empty folder' }));
            mark();
          };
          if (loaded.has(path)) {
            fill(loaded.get(path));
            return;
          }
          replace(inside, h('p', { class: 'hint code-note', text: 'Loading…' }));
          try {
            const children = await listFolder(path);
            if (!gone && mine === treeTurn) fill(children);
          } catch (err) {
            filled = false;
            if (!gone) replace(inside, h('p', { class: 'hint code-note', text: errorText(err) }));
          }
        };
        if (open.has(path)) unfold();
        add(item, btn, inside);
      } else {
        const btn = row(entry.name, { iconName: 'file', level, mark: status.get(path), onClick: () => show(path, 'file') });
        btn.dataset.path = path;
        add(item, btn);
      }
      add(list, item);
    }
    if (entries.length > MAX_ENTRIES) add(list, h('li', null, h('p', { class: 'hint code-note', text: `${entries.length - MAX_ENTRIES} more are not shown.` })));
    return list;
  }

  async function renderTree() {
    const mine = (treeTurn += 1);
    const label = wide ? 'Show only the project folder' : 'Show the whole home folder';
    homeBtn.setAttribute('aria-pressed', String(wide));
    homeBtn.title = label;
    homeBtn.setAttribute('aria-label', label);
    homeBtn.hidden = folder() === '.';
    where.textContent = folderName(root());
    if (!tree.firstChild) replace(tree, h('p', { class: 'hint code-note', text: 'Loading…' }));
    try {
      if (!home) await listFolder('.');
      const entries = await listFolder(root());
      // The unfolded folders as well, before anything is replaced: so nothing flickers or jumps.
      const next = new Map();
      await Promise.all(Array.from(open).slice(0, 60).map((path) => listFolder(path).then((list) => next.set(path, list), () => open.delete(path))));
      if (gone || mine !== treeTurn) return;
      loaded = next;
      const at = tree.scrollTop;
      keepFocus(tree, () => replace(tree, entries.length ? renderEntries(entries, root(), 0, mine)
        : h('p', { class: 'hint code-note', text: 'This folder is empty. The agent can create files here, and you can upload some in the Files tab.' })));
      tree.scrollTop = at;
      mark();
    } catch (err) {
      if (gone || mine !== treeTurn) return;
      if (err.status === 404 && !wide) {
        replace(tree, h('p', { class: 'hint code-note', text: 'This folder does not exist yet. It is created when you send the first message.' }));
      } else {
        replace(tree, h('p', { class: 'hint code-note', text: err.status === 503 || err.status === 502
          ? 'The files can be read only while the program’s desktop is running.' : errorText(err) }),
        button('Try again', { icon: 'restart', cls: 'small', onClick: () => renderTree() }));
      }
    }
  }

  function renderChanges() {
    sideTabs.changes.textContent = changes.length ? `Changes ${changes.length}` : 'Changes';
    keepFocus(changeList, () => replace(changeList, changes.length
      ? h('ul', null, changes.map((change) => {
        const btn = row(shownPath(change.path, folder()), { iconName: 'file', level: 0, mark: change.status, onClick: () => show(change.path, 'diff') });
        btn.dataset.path = change.path;
        return h('li', null, btn);
      }))
      : h('p', { class: 'hint code-note', text: 'This session has not changed any files yet.' })));
    mark();
  }

  function mark() {
    for (const btn of sideEl.querySelectorAll('[data-path]')) {
      const on = shown?.path === btn.dataset.path;
      btn.classList.toggle('is-open', on);
      if (on) btn.setAttribute('aria-current', 'true');
      else btn.removeAttribute('aria-current');
    }
  }

  function showSide(name) {
    side = name;
    choose(sideTabs, side);
    tree.hidden = where.hidden = side !== 'tree';
    changeList.hidden = side !== 'changes';
  }

  // --- the viewer ----------------------------------------------------------------------------
  function emptyView() {
    viewHead.hidden = true;
    replace(viewBody, h('div', { class: 'state-block' }, icon('file', 'big'),
      h('p', { text: 'Pick a file on the left to read it. Files that the agent changed are marked, and show what is different.' })));
  }

  function closeFile() {
    turn += 1;
    shown = null;
    emptyView();
    mark();
  }

  function fileText(file) {
    if (file.binary) return h('p', { class: 'hint code-note', text: `This is not a text file (${bytes(file.size)}). You can download it in the Files tab.` });
    const text = file.text.endsWith('\n') ? file.text.slice(0, -1) : file.text;
    const count = text.split('\n').length;
    return [file.truncated ? h('p', { class: 'hint code-note', text: `Only the beginning is shown: the file is ${bytes(file.size)}.` }) : null,
      h('div', { class: 'code-text', tabIndex: 0, role: 'group', 'aria-label': `Contents of ${baseName(file.path)}` },
        h('pre', { class: 'code-gutter', 'aria-hidden': 'true', text: Array.from({ length: count }, (_, i) => i + 1).join('\n') }),
        h('pre', { class: 'code-source', text: text || ' ' }))];
  }

  async function show(path, view = 'file', { quiet = false } = {}) {
    const mine = (turn += 1);
    const change = status.get(path);
    const session = ctx.session();
    const wanted = (view === 'diff' && change && session) || change === 'deleted' ? 'diff' : 'file';
    const same = shown?.path === path && shown.view === wanted;
    shown = { path, view: wanted };
    viewHead.hidden = false;
    viewTitle.textContent = shownPath(path, folder());
    viewTitle.title = `~/${path}`;
    viewSeg.hidden = !change;
    viewTabs.file.disabled = change === 'deleted';
    choose(viewTabs, wanted);
    mark();
    if (!quiet) {
      viewInfo.textContent = '';
      replace(viewBody, h('div', { class: 'state-block' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading…' })));
      ctx.onOpen?.();
    }
    let at = [0, 0];
    try {
      if (wanted === 'diff') {
        const diff = await api.get(withQuery(`${base}/code/sessions/${session.id}/diff`, { path }));
        if (gone || mine !== turn) return;
        viewInfo.textContent = diff.known ? `${CHANGE_LABEL[diff.status]} ${diffTotals(diff)}` : CHANGE_LABEL[diff.status];
        at = [viewBody.scrollTop, viewBody.scrollLeft];
        replace(viewBody, diff.known ? diffView(diff, { label: path })
          : h('p', { class: 'hint code-note', text: 'This file was changed, but there is no text to compare: it is not a text file, or it is too big.' }));
      } else {
        const file = await api.get(withQuery(`${base}/code/file`, { path }));
        if (gone || mine !== turn) return;
        viewInfo.textContent = bytes(file.size);
        at = [viewBody.scrollTop, viewBody.scrollLeft];
        replace(viewBody, fileText(file));
      }
      if (quiet && same) [viewBody.scrollTop, viewBody.scrollLeft] = at;
    } catch (err) {
      if (gone || mine !== turn) return;
      replace(viewBody, h('div', { class: 'state-block is-error' }, icon('warn', 'big'),
        h('p', { text: err.status === 404 ? 'This file is not there any more.' : errorText(err) }),
        button('Try again', { icon: 'restart', onClick: () => show(path, view) })));
    }
  }

  function setChanges(list) {
    changes = list || [];
    status = new Map(changes.map((c) => [c.path, c.status]));
    renderChanges();
    if (shown) viewSeg.hidden = !status.has(shown.path);
  }

  function refresh() {
    renderTree();
    if (shown) show(shown.path, shown.view, { quiet: true });
  }

  showSide('tree');
  emptyView();
  renderChanges();
  renderTree();

  return {
    side: sideEl,
    viewer: viewEl,
    /** Another session is shown: its folder and its changes. */
    showSession() {
      wide = false;
      closeFile();
      setChanges([]);
      clear(tree);
      renderTree();
    },
    setChanges,
    open(path, view) {
      for (const dir of parents(path)) open.add(dir);
      return show(path, view);
    },
    refresh,
    refreshSoon: debounce(() => {
      if (!gone) refresh();
    }, 400),
    destroy() {
      gone = true;
    },
  };
}
