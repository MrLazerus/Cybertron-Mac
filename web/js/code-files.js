// The Code tab's files: the tree, the list of what a session changed, and the viewer with its editor.

import { api, errorText, withQuery } from './api.js';
import { add, bytes, button, clear, debounce, h, icon, replace } from './dom.js';
import { CHANGE_LABEL, baseName, diffTotals, folderName, joinPath, parents, shownPath, sortEntries } from './code-model.js';
import { createEditor, splitEnds } from './code-editor.js';
import { diffView } from './code-view.js';
import { confirmDialog, openModal, promptDialog, toast, toastError } from './modal.js';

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
 * ctx: {programId, session() → session or null, onOpen()}. Returns {side, viewer, showSession(), setChanges(list), open(path, view), refresh(), dirty, canLeave(), destroy()}.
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
  let doc = null; // the file in the editor: {path, version, crlf, editor, saving}; it stays while its changes are shown

  const folder = () => ctx.session()?.folder || '.';
  const root = () => (wide ? '.' : folder());

  // --- elements ---------------------------------------------------------------------------
  const sideTabs = { tree: segButton('Files', () => showSide('tree')), changes: segButton('Changes', () => showSide('changes')) };
  const homeBtn = button('Show the whole home folder', { icon: 'folder', iconOnly: true, cls: 'ghost small', onClick: () => {
    wide = !wide;
    renderTree();
  } });
  const newBtn = button('New file', { icon: 'plus', iconOnly: true, cls: 'ghost small', onClick: () => newFile() });
  const refreshBtn = button('Refresh the files', { icon: 'restart', iconOnly: true, cls: 'ghost small', onClick: () => refresh() });
  const where = h('p', { class: 'code-where' });
  const tree = h('div', { class: 'code-tree' });
  const changeList = h('div', { class: 'code-tree', hidden: true });
  const sideEl = h('section', { class: 'code-side', 'aria-label': 'Files of the project' },
    h('header', { class: 'code-side-head' }, h('div', { class: 'seg seg-sm', role: 'group', 'aria-label': 'What to list' }, Object.values(sideTabs)),
      h('span', { class: 'spacer' }), newBtn, homeBtn, refreshBtn),
    where, tree, changeList);

  const viewTitle = h('h2', { class: 'code-file-name' });
  const viewInfo = h('span', { class: 'muted small' });
  const viewTabs = { file: segButton('File', () => show(shown.path, 'file')), diff: segButton('Changes', () => show(shown.path, 'diff')) };
  const viewSeg = h('div', { class: 'seg seg-sm', role: 'group', 'aria-label': 'What to show of this file', hidden: true }, Object.values(viewTabs));
  const undoBtn = button('Undo', { icon: 'reset', iconOnly: true, cls: 'ghost small', onClick: () => doc?.editor.undo() });
  const redoBtn = button('Redo', { icon: 'restart', iconOnly: true, cls: 'ghost small', onClick: () => doc?.editor.redo() });
  const findBtn = button('Find in this file', { icon: 'search', iconOnly: true, cls: 'ghost small', onClick: () => doc?.editor.find() });
  const saveBtn = button('Save', { icon: 'check', cls: 'primary small', title: 'Save (Ctrl or Cmd + S)', onClick: () => save() });
  const tools = h('div', { class: 'code-edit-tools', role: 'group', 'aria-label': 'Edit', hidden: true }, undoBtn, redoBtn, findBtn, saveBtn);
  const viewHead = h('header', { class: 'code-view-head', hidden: true }, viewTitle, viewInfo, h('span', { class: 'spacer' }), tools, viewSeg,
    button('Close this file', { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => canLeave().then((ok) => ok && closeFile()) }));
  const viewNote = h('div', { role: 'status' });
  const viewBody = h('div', { class: 'code-view-body' });
  const viewEl = h('section', { class: 'code-viewer', 'aria-label': 'File' }, viewHead, viewNote, viewBody);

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
        const btn = row(entry.name, { iconName: 'file', level, mark: status.get(path), onClick: () => go(path, 'file') });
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
        const btn = row(shownPath(change.path, folder()), { iconName: 'file', level: 0, mark: change.status, onClick: () => go(change.path, 'diff') });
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
      h('p', { text: 'Pick a file on the left to read or edit it. Files that the agent changed are marked, and show what is different.' })));
  }

  function dropDoc() {
    doc?.editor.destroy();
    doc = null;
    replace(viewNote);
    tools.hidden = true;
  }

  function closeFile() {
    turn += 1;
    shown = null;
    dropDoc();
    emptyView();
    mark();
  }

  // --- editing ---------------------------------------------------------------------------------
  const dirty = () => Boolean(doc?.editor.dirty);

  /** True, or a promise: may the file that is open be left? */
  function canLeave() {
    if (!dirty()) return Promise.resolve(true);
    return confirmDialog({ title: 'Unsaved changes', message: `Discard your changes to ${baseName(doc.path)}?`, detail: 'They are not saved yet.',
      confirmLabel: 'Discard', cancelLabel: 'Keep editing', danger: true });
  }

  async function go(path, view) {
    if (doc && doc.path !== path && !(await canLeave())) return;
    await show(path, view);
  }

  function editState() {
    const on = Boolean(doc) && shown?.view === 'file';
    tools.hidden = !on;
    if (!on) return;
    const idle = Boolean(doc.saving) || !dirty();
    if (idle && document.activeElement === saveBtn) doc.editor.focus(); // a button that is off loses the keyboard
    saveBtn.disabled = idle;
    viewTitle.textContent = `${dirty() ? '● ' : ''}${shownPath(doc.path, folder())}`;
    viewTitle.setAttribute('aria-label', `${shownPath(doc.path, folder())}${dirty() ? ', not saved' : ''}`);
  }

  /** Put the editor on the page, with the file as the server gave it. */
  function edit(file, ends) {
    dropDoc();
    const mine = { path: file.path, version: file.version, crlf: ends.crlf, saving: false };
    mine.editor = createEditor({ path: file.path, text: ends.text, label: `Contents of ${baseName(file.path)}`, onChange: () => doc === mine && editState(), onSave: () => save() });
    // What a text box cannot hold as it is must not be saved from it.
    if (mine.editor.text !== ends.text) {
      mine.editor.destroy();
      return false;
    }
    doc = mine;
    replace(viewBody, doc.editor.root);
    editState();
    return true;
  }

  function note(text, ...actions) {
    replace(viewNote, text ? h('div', { class: 'callout callout-warn code-changed' }, icon('warn'), h('div', null, h('p', { text }), actions.length ? h('div', { class: 'form-actions' }, actions) : null)) : null);
  }

  /** The file as it is now: for the editor that is open. */
  function takeFile(file) {
    if (file.version === doc.version) return;
    if (dirty()) {
      note('This file was changed meanwhile, by the agent or a command. Your own changes are still here, and not saved.',
        button('Drop mine and load it', { cls: 'small', onClick: () => show(doc.path, 'file', { fresh: true }) }));
      return;
    }
    const ends = file.version ? splitEnds(file.text) : null;
    if (!ends) {
      show(doc.path, 'file', { fresh: true });
      return;
    }
    doc.version = file.version;
    doc.crlf = ends.crlf;
    doc.editor.setText(ends.text);
    note('');
  }

  /** What to do when the file is not as it was when it was opened: 'mine', 'theirs' or null. */
  function askConflict(path) {
    return new Promise((resolve) => {
      let answer = null;
      const pick = (value) => () => {
        answer = value;
        modal.close();
      };
      const keep = button('Keep editing', { cls: 'ghost', onClick: pick(null) });
      const modal = openModal({
        title: 'This file was changed meanwhile',
        cls: 'modal-sm',
        body: [h('p', { class: 'modal-text', text: `${baseName(path)} is not as it was when you opened it: the agent or a command changed or deleted it. Nothing is saved yet.` }),
          h('p', { class: 'hint', text: 'Save mine replaces what is there now with your text. Load theirs drops your changes.' })],
        actions: [keep, button('Load theirs', { onClick: pick('theirs') }), button('Save mine', { cls: 'danger', onClick: pick('mine') })],
        onClose: () => resolve(answer),
      });
      keep.focus();
    });
  }

  async function save() {
    const mine = doc;
    if (!mine || mine.saving || !mine.editor.dirty) return;
    mine.saving = true;
    editState();
    const text = mine.editor.text;
    const put = (version) => api.put(`${base}/code/file`, { path: mine.path, text: mine.crlf ? text.replace(/\n/g, '\r\n') : text, version });
    try {
      let res;
      try {
        res = await put(mine.version);
      } catch (err) {
        if (err.data?.code !== 'changed') throw err;
        if (gone) return;
        const answer = doc === mine ? await askConflict(mine.path) : null;
        if (gone) return;
        if (doc !== mine) { // it was left meanwhile, and another file may be open now
          toast(`${baseName(mine.path)} was not saved: it had been changed by the agent or a command.`, { kind: 'info' });
          return;
        }
        if (answer === 'theirs') show(mine.path, 'file', { fresh: true });
        if (answer !== 'mine') return;
        const now = await api.get(withQuery(`${base}/code/file`, { path: mine.path })).catch((e) => {
          if (e.status === 404) return { version: null };
          throw e;
        });
        if (now.version === null && now.text !== undefined) throw new Error('It is not a text file any more.');
        res = await put(now.version);
      }
      mine.version = res.version;
      mine.editor.saved(text);
      if (gone) return;
      if (doc === mine) {
        note('');
        viewInfo.textContent = bytes(res.size);
      }
      toast(`${baseName(mine.path)} is saved.`, { kind: 'ok', timeout: 2500 });
      renderTree();
    } catch (err) {
      if (!gone) toastError(err, 'Not saved');
    } finally {
      mine.saving = false;
      if (!gone && doc === mine) editState();
    }
  }

  async function newFile() {
    if (!(await canLeave())) return;
    const left = doc?.editor.text; // what may be dropped
    const dir = root() === '.' ? '' : `${root()}/`;
    const name = await promptDialog({ title: 'New file', label: `Name, in ${folderName(root())}`, placeholder: 'for example: src/main.py', confirmLabel: 'Create',
      validate: (text) => (/^[/~]/.test(text) || text.split('/').includes('..') || text.endsWith('/') ? 'Write a name inside this folder.' : '') });
    if (name == null || gone) return;
    const path = `${dir}${name}`.replace(/\/{2,}/g, '/').replace(/(^|\/)(\.\/)+/g, '$1');
    try {
      await api.put(`${base}/code/file`, { path, text: '', version: null });
    } catch (err) {
      if (err.data?.code === 'changed') toast('There is a file with this name already. It is opened now.', { kind: 'info' });
      else {
        toastError(err, 'Not created');
        return;
      }
    }
    if (gone) return;
    if (doc && doc.editor.text !== left && !(await canLeave())) {
      renderTree();
      return;
    }
    dropDoc();
    for (const part of parents(path)) open.add(part);
    renderTree();
    await show(path, 'file');
    doc?.editor.focus();
  }

  /** A file that is only shown. why: what keeps it from being edited. */
  function fileText(file, why) {
    if (file.binary) return h('p', { class: 'hint code-note', text: `This is not a text file (${bytes(file.size)}). You can download it in the Files tab.` });
    const text = file.text.endsWith('\n') ? file.text.slice(0, -1) : file.text;
    const count = text.split('\n').length;
    return [h('p', { class: 'hint code-note', text: file.truncated ? `Only the beginning is shown, and it cannot be edited here: the file is ${bytes(file.size)}.` : why }),
      h('div', { class: 'code-text', tabIndex: 0, role: 'group', 'aria-label': `Contents of ${baseName(file.path)}` },
        h('pre', { class: 'code-gutter', 'aria-hidden': 'true', text: Array.from({ length: count }, (_, i) => i + 1).join('\n') }),
        h('pre', { class: 'code-source', text: text || ' ' }))];
  }

  /** quiet: the same file again, brought up to date. fresh: without what the editor has. */
  async function show(path, view = 'file', { quiet = false, fresh = false } = {}) {
    const mine = (turn += 1);
    const change = status.get(path);
    const session = ctx.session();
    const wanted = view === 'diff' && change && session ? 'diff' : 'file';
    const same = shown?.path === path && shown.view === wanted;
    shown = { path, view: wanted };
    if (doc && (fresh || doc.path !== path)) dropDoc();
    viewTitle.removeAttribute('aria-label');
    viewHead.hidden = false;
    viewTitle.textContent = shownPath(path, folder());
    viewTitle.title = `~/${path}`;
    viewSeg.hidden = !change;
    choose(viewTabs, wanted);
    mark();
    editState();
    if (doc && wanted === 'file') {
      // It is open already: with what was typed, and where it was read.
      if (doc.editor.root.parentNode !== viewBody) {
        const place = doc.place;
        replace(viewBody, doc.editor.root);
        if (place) doc.editor.place = place;
      }
      doc.editor.shown();
      if (!quiet) ctx.onOpen?.();
      const asked = doc;
      const version = doc.version;
      try {
        const file = await api.get(withQuery(`${base}/code/file`, { path }));
        // Saved meanwhile: then this may be how the file was before.
        if (gone || mine !== turn || doc !== asked || doc.saving || doc.version !== version) return;
        viewInfo.textContent = bytes(file.size);
        takeFile(file);
      } catch (err) {
        if (gone || mine !== turn || doc !== asked || doc.saving || doc.version !== version || err.status !== 404) return;
        if (dirty()) note('This file was deleted meanwhile, by the agent or a command. Your text is still here. Save it to make the file again.');
        else {
          dropDoc();
          show(path, 'file');
        }
      }
      return;
    }
    if (doc && doc.editor.root.parentNode === viewBody) doc.place = doc.editor.place;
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
        const ends = file.version ? splitEnds(file.text) : null;
        if (!ends || !edit(file, ends)) {
          dropDoc();
          replace(viewBody, fileText(file, file.version ? 'This file can only be read here: it mixes different kinds of line ends, and saving would change them.'
            : 'This file can only be read here: it is not plain UTF-8 text, and saving would change it.'));
        }
      }
      if (quiet && same) [viewBody.scrollTop, viewBody.scrollLeft] = at;
    } catch (err) {
      if (gone || mine !== turn) return;
      if (wanted === 'file' && err.status === 404 && change && session) {
        show(path, 'diff', { quiet }); // the agent deleted it: what was in it can still be seen
        return;
      }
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
      setChanges([]); // first: what is shown depends on them
      // What is not saved stays open: paths do not depend on the session.
      if (!dirty()) closeFile();
      else if (shown.view === 'diff') show(doc.path, 'file');
      else editState();
      clear(tree);
      renderTree();
    },
    setChanges,
    open(path, view) {
      for (const dir of parents(path)) open.add(dir);
      return go(path, view);
    },
    refresh,
    refreshSoon: debounce(() => {
      if (!gone) refresh();
    }, 400),
    get dirty() {
      return dirty();
    },
    canLeave,
    destroy() {
      gone = true;
      dropDoc();
    },
  };
}
