// Brain tab: markdown files that shape a program (SPEC §5 "Brain").
// Also used with programId = null inside global settings to manage the shared brain only.

import { api, errorText, upload, withQuery } from '../api.js';
import { add, h, button, icon, clear, replace, bytes, relTime, debounce, dropZone, readFileText, busy } from '../dom.js';
import { getProgram, scope } from '../store.js';
import { setMarkdown } from '../markdown.js';
import { confirmDialog, promptDialog, openModal, toast, toastError } from '../modal.js';
import { audienceChip, editAudience, LATER_HINT } from '../audience.js';
import { infoButton } from '../feature-toggle.js';
import { SWITCH_INFO } from '../switch-texts.js';
import { hasInstructions, openInstructions } from './teams-instructions.js';

export const BRAIN_NAME_RE = /^[A-Za-z0-9._ -]{1,80}\.md$/;
const MAX_UPLOAD = 1024 * 1024;
/** What the brain pickers accept: markdown/text files, or a .zip of them (imported by the grid). */
export const BRAIN_ACCEPT = '.md,.markdown,.txt,.zip,text/markdown,text/plain,application/zip,application/x-zip-compressed';
export const MAX_ZIP = 50 * 1024 * 1024;
export const ZIP_TOO_BIG = 'over 50 MB; split the archive or add the files one by one';

export const isZip = (file) => /\.zip$/i.test(String(file?.name || ''));

/** POST a .zip to a brain import route (program id, or null for the shared brain). */
export function importZip(programId, file, options = {}) {
  const base = programId == null ? '/api/brain/shared/import' : `/api/programs/${programId}/brain/import`;
  return upload(withQuery(base, { filename: file.name }), file, { ...options, method: 'POST', contentType: 'application/zip' });
}

/** The entries of an archive that did not become brain files, with the reason for each. */
export function showSkipped(archive, skipped) {
  showSkippedGroups(`Skipped in ${archive}`, [{ archive, skipped }]);
}

/** The same for several archives at once: one list per archive, under its name. */
function showSkippedGroups(title, groups) {
  const lists = [];
  for (const group of groups) {
    if (!group.skipped.length) continue;
    if (groups.length > 1) lists.push(h('p', { class: 'small', text: group.archive }));
    lists.push(h('ul', { class: 'skip-list' }, group.skipped.map((item) => h('li', { class: 'skip-item' },
      h('span', { class: 'skip-source mono', text: String(item?.source ?? '') }),
      h('span', { class: 'muted small', text: String(item?.reason ?? '') })))));
  }
  const close = button('Close', { cls: 'primary' });
  const modal = openModal({
    title,
    body: h('div', { class: 'stack' },
      h('p', { class: 'hint', text: 'These entries were not turned into brain files. The archive itself is kept for the program, which can unpack and inspect them.' }),
      ...lists),
    actions: [close],
  });
  close.addEventListener('click', () => modal.close());
}

/** Toast "Imported N files from X.zip, skipped M"; the skipped list is one click away. With
 *  skipped entries the toast stays until it is dismissed: it is the only way to the reasons. */
export function reportImport(res, fallbackName = 'archive.zip') {
  const archive = typeof res?.archive === 'string' && res.archive ? res.archive : fallbackName;
  const imported = Array.isArray(res?.imported) ? res.imported : [];
  const skipped = Array.isArray(res?.skipped) ? res.skipped : [];
  const text = `Imported ${imported.length} file${imported.length === 1 ? '' : 's'} from ${archive}, skipped ${skipped.length}`;
  toast(text, {
    kind: imported.length || !skipped.length ? 'ok' : 'error',
    timeout: skipped.length ? 0 : null,
    action: skipped.length ? { label: 'Show skipped', onClick: () => showSkipped(archive, skipped) } : null,
  });
}

/** Several imports at once (the wizard): one toast, so none is pushed out by the others, and
 *  one skipped list grouped by archive. reports: [[response, fallbackName], ...]. */
export function reportImports(reports) {
  if (reports.length === 1) return reportImport(...reports[0]);
  if (!reports.length) return;
  const groups = reports.map(([res, fallbackName]) => ({
    archive: typeof res?.archive === 'string' && res.archive ? res.archive : (fallbackName || 'archive.zip'),
    imported: Array.isArray(res?.imported) ? res.imported.length : 0,
    skipped: Array.isArray(res?.skipped) ? res.skipped : [],
  }));
  const imported = groups.reduce((n, g) => n + g.imported, 0);
  const skipped = groups.reduce((n, g) => n + g.skipped.length, 0);
  toast(`Imported ${imported} file${imported === 1 ? '' : 's'} from ${groups.length} archives, skipped ${skipped}`, {
    kind: imported || !skipped ? 'ok' : 'error',
    timeout: skipped ? 0 : null,
    action: skipped ? { label: 'Show skipped', onClick: () => showSkippedGroups('Skipped in the imported archives', groups) } : null,
  });
}

/** Turn an arbitrary file name into a valid brain file name, or '' if hopeless. */
export function brainName(raw) {
  let name = String(raw || '').trim().replace(/\.(markdown|mdown|txt|text)$/i, '.md');
  if (!/\.md$/i.test(name)) name += '.md';
  name = name.replace(/\.md$/i, '');
  name = name.replace(/[^A-Za-z0-9._ -]+/g, '-').replace(/^[-. ]+|[-. ]+$/g, '').slice(0, 77);
  return name ? `${name}.md` : '';
}

function sortFiles(files) {
  const rank = (f) => {
    if (f.scope !== 'shared') {
      if (f.name === 'IDENTITY.md') return 0;
      if (f.name === 'MEMORY.md') return 2;
      return 1;
    }
    return 3;
  };
  return files.slice().sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name));
}

export function mountBrain(container, programId, ctx = null) {
  const subs = scope();
  const id = programId == null ? null : Number(programId);
  const sharedOnly = id == null;
  let files = [];
  let budget = { always: 0, total: 48000 };
  // The open file: {scope, name, original, mode, enabled, updatedAt, savedPending, stale}.
  // `original` is the text as last loaded or saved; the editor is dirty when the textarea
  // differs from it. The object is replaced only when another file is opened; a background
  // refresh of the same file patches it in place.
  let current = null;
  let openSeq = 0; // bumps on every user-initiated open, so only the latest one applies
  let uploadScope = sharedOnly ? 'shared' : 'program';
  let layout = 'split';
  let destroyed = false;
  let listError = null;
  let loaded = false;

  const listUrl = sharedOnly ? '/api/brain/shared' : `/api/programs/${id}/brain`;
  const fileUrl = (scopeName, name) => (scopeName === 'shared'
    ? `/api/brain/shared/${encodeURIComponent(name)}`
    : `/api/programs/${id}/brain/${encodeURIComponent(name)}`);
  const keyOf = (f) => `${f.scope === 'shared' ? 'shared' : 'program'}/${f.name}`;

  // --- left: list ---
  const meter = h('div', { class: 'budget' });
  const listEl = h('ul', { class: 'brain-list' });
  const picker = h('input', { type: 'file', accept: BRAIN_ACCEPT, multiple: true, hidden: true });
  const scopeSeg = sharedOnly ? null : h('div', { class: 'seg', role: 'group', 'aria-label': 'Where new files go' },
    ['program', 'shared'].map((s) => h('button', {
      type: 'button', class: s === uploadScope ? 'is-on' : '', dataset: { scope: s },
      title: s === 'program' ? 'New files apply to this program only' : 'New files apply to every program',
      text: s === 'program' ? 'This program' : 'Shared',
      onClick: (e) => {
        uploadScope = s;
        for (const b of scopeSeg.children) b.classList.toggle('is-on', b === e.currentTarget);
      },
    })));
  const drop = h('div', { class: 'dropzone' },
    icon('upload'),
    h('p', null, 'Drop ', h('code', { text: '.md' }), ' files or a ', h('code', { text: '.zip' }), ' here'),
    h('div', { class: 'drop-actions' },
      button('Choose files', { cls: 'small', onClick: () => picker.click() }),
      button('New file', { icon: 'plus', cls: 'small ghost', onClick: newFile }),
      sharedOnly ? null : button('Review structure', {
        icon: 'brain', cls: 'small ghost',
        title: 'The program reads its whole brain, unpacks imported archives and reports how to structure it better. Nothing is changed.',
        onClick: (e) => reviewStructure(e.currentTarget),
      })),
    scopeSeg, picker);
  // A program from a ready-made team: its instructions with the defaults they started from.
  const fromTeam = !sharedOnly && hasInstructions(getProgram(id)) ? h('div', { class: 'brain-team' },
    h('p', { class: 'hint', text: 'This program was made from a ready-made team.' }),
    button('Team instructions', { icon: 'team', cls: 'small', onClick: () => openInstructions(id) })) : null;
  const side = h('div', { class: 'brain-side' }, meter, fromTeam, listEl, drop);

  // --- right: editor ---
  const edName = h('h2', { class: 'editor-name' });
  const edBadges = h('span', { class: 'editor-badges' });
  const dirtyDot = h('span', { class: 'dirty-dot', title: 'Unsaved changes', hidden: true });
  const layoutSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Editor layout' },
    ['edit', 'split', 'preview'].map((mode) => h('button', {
      type: 'button', class: mode === layout ? 'is-on' : '', text: mode,
      onClick: () => setLayout(mode),
    })));
  const saveBtn = button('Save', { icon: 'check', cls: 'primary', onClick: save });
  const textarea = h('textarea', { class: 'editor-text', spellcheck: false, 'aria-label': 'Markdown source' });
  const preview = h('div', { class: 'editor-preview md', 'aria-label': 'Preview' });
  const edFoot = h('div', { class: 'editor-foot hint' });
  const editorPanes = h('div', { class: 'editor-panes layout-split' }, textarea, preview);
  const editor = h('div', { class: 'brain-editor', hidden: true },
    h('header', { class: 'editor-head' },
      h('div', { class: 'editor-title' }, edName, dirtyDot, edBadges),
      layoutSeg, saveBtn),
    editorPanes, edFoot);
  const placeholder = h('div', { class: 'state-block' });
  const root = h('section', { class: 'brain' }, side, h('div', { class: 'brain-main' }, placeholder, editor));
  add(container, root);

  const isDirty = () => Boolean(current) && textarea.value !== current.original;

  function setLayout(mode) {
    layout = mode;
    editorPanes.className = `editor-panes layout-${mode}`;
    Array.from(layoutSeg.children).forEach((b) => b.classList.toggle('is-on', b.textContent === mode));
    if (mode !== 'edit') setMarkdown(preview, textarea.value);
  }

  function renderPlaceholder() {
    placeholder.hidden = Boolean(current);
    editor.hidden = !current;
    if (current) return;
    clear(placeholder);
    if (!loaded && !listError) {
      add(placeholder, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading brain…' }));
    } else if (listError) {
      placeholder.className = 'state-block is-error';
      add(placeholder, icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(listError) }),
        button('Retry', { icon: 'restart', onClick: () => loadList() }));
      return;
    } else if (!files.length) {
      add(placeholder, icon('brain', 'big'), h('h2', { text: 'Empty brain' }),
        h('p', { class: 'muted', text: sharedOnly
          ? `Shared files are given to every program, or to the programs you choose under "Shared with": house rules, company facts, tone of voice. ${LATER_HINT}`
          : 'Feed this program markdown files: who it is, how you work, what it must know.' }),
        h('p', { class: 'hint', text: 'ALWAYS files are placed in every prompt. REFERENCE files are listed by title and opened by the program when it needs them.' }),
        button('Create a file', { icon: 'plus', cls: 'primary', onClick: newFile }));
    } else {
      add(placeholder, icon('file', 'big'), h('p', { class: 'empty', text: 'Select a file to read or edit it' }));
    }
    placeholder.className = 'state-block';
  }

  function renderMeter() {
    clear(meter);
    if (sharedOnly && !budget.always) {
      meter.hidden = true;
      return;
    }
    meter.hidden = false;
    const ratio = budget.total ? budget.always / budget.total : 0;
    const over = ratio > 1;
    const bar = h('progress', { class: ['budget-bar', over ? 'is-over' : ratio > 0.8 ? 'is-high' : ''], max: 100, value: Math.min(100, Math.round(ratio * 100)) });
    add(meter, 
      h('div', { class: 'budget-row' },
        h('span', { class: 'label', text: 'Always-on budget' }),
        h('span', { class: ['budget-num', over ? 'error-text' : ''], text: `${budget.always.toLocaleString()} / ${budget.total.toLocaleString()} chars` })),
      bar,
      over ? h('p', { class: 'hint error-text', text: 'Over budget: the overflow is demoted to reference for each run.' }) : null);
  }

  function renderList() {
    clear(listEl);
    const sorted = sortFiles(files);
    if (loaded && !sorted.length) {
      add(listEl, h('li', { class: 'empty brain-none', text: 'No files yet' }));
    }
    for (const file of sorted) {
      const scopeName = file.scope === 'shared' ? 'shared' : 'program';
      const selected = current && current.scope === scopeName && current.name === file.name;
      const byProgram = file.name === 'MEMORY.md' && scopeName === 'program';
      const row = h('li', { class: ['brain-row', selected ? 'is-active' : '', file.enabled === false ? 'is-off' : ''] });
      const open = h('button', { type: 'button', class: 'brain-open', onClick: () => select(scopeName, file.name) },
        h('span', { class: 'brain-name' }, icon(byProgram ? 'brain' : 'file'), h('span', { text: file.name })),
        h('span', { class: 'brain-meta' },
          sharedOnly ? null : h('span', { class: ['badge', scopeName === 'shared' ? 'badge-shared' : 'badge-program'], text: scopeName === 'shared' ? 'Shared' : 'Program' }),
          file.name === 'IDENTITY.md' && scopeName === 'program' ? h('span', { class: 'badge badge-pin', text: 'Identity' }) : null,
          byProgram || file.writable_by_program ? h('span', { class: 'badge badge-memory', text: 'Written by the program' }) : null,
          h('span', { class: 'muted small', text: `${bytes(file.size)}${file.updated_at ? ` · ${relTime(file.updated_at)}` : ''}` })));
      const modeSeg = h('div', { class: 'seg seg-sm', role: 'group', 'aria-label': `Mode for ${file.name}` },
        ['always', 'reference'].map((mode) => h('button', {
          type: 'button', class: file.mode === mode ? 'is-on' : '', text: mode === 'always' ? 'Always' : 'Ref',
          title: mode === 'always' ? 'Included in every prompt' : 'Listed by title; the program opens it on demand',
          onClick: (e) => patch(file, { mode }, e.currentTarget),
        })));
      const enable = h('label', { class: 'switch', title: file.enabled === false ? 'Disabled: ignored by the program' : 'Enabled' },
        h('input', {
          type: 'checkbox', checked: file.enabled !== false, 'aria-label': `Enable ${file.name}`,
          onChange: (e) => patch(file, { enabled: e.currentTarget.checked }, e.currentTarget),
        }),
        h('span', { class: 'switch-track' }));
      const about = infoButton(`the switch of ${file.name}`, SWITCH_INFO.brainFile);
      const del = button(`Delete ${file.name}`, { icon: 'trash', iconOnly: true, cls: 'ghost danger small', onClick: () => remove(file) });
      // Settings › Shared brain: who each file is shared with ("Shared with", saved on its own).
      const shareWith = sharedOnly && scopeName === 'shared' ? audienceChip(file.audience ?? null, () => chooseAudience(file)) : null;
      add(row, open, h('div', { class: 'brain-controls' }, shareWith, modeSeg, enable, about.btn, del), about.panel);
      add(listEl, row);
    }
  }

  async function loadList() {
    try {
      const res = await api.get(listUrl);
      if (destroyed) return;
      files = Array.isArray(res?.files) ? res.files.map((f) => ({ ...f, scope: f.scope || (sharedOnly ? 'shared' : 'program') })) : [];
      budget = { always: Number(res?.always_chars) || 0, total: Number(res?.budget_chars) || 48000 };
      listError = null;
      loaded = true;
    } catch (err) {
      if (destroyed) return;
      listError = err;
    }
    renderMeter();
    renderList();
    renderPlaceholder();
    // The open file changed underneath us (e.g. the program wrote MEMORY.md): refresh if clean.
    if (current && !isDirty()) {
      const meta = files.find((f) => keyOf(f) === `${current.scope}/${current.name}`);
      if (!meta) {
        current = null;
        renderPlaceholder();
      } else if (current.savedPending) {
        // Our own save: the editor already holds exactly what the server has. Adopt the new
        // timestamp instead of fetching the file again (a refetch here used to overwrite
        // whatever was typed right after Ctrl+S).
        current.savedPending = false;
        current.updatedAt = meta.updated_at;
        current.mode = meta.mode;
        current.enabled = meta.enabled;
        renderEditorHead();
      } else if (meta.updated_at !== current.updatedAt) {
        refreshOpen(meta);
      } else {
        current.mode = meta.mode;
        current.enabled = meta.enabled;
        renderEditorHead();
      }
    }
  }
  const reloadSoon = debounce(loadList, 250);

  function renderEditorHead() {
    if (!current) return;
    edName.textContent = current.name;
    const dirty = isDirty();
    dirtyDot.hidden = !dirty;
    saveBtn.disabled = !dirty;
    replace(edBadges,
      h('span', { class: ['badge', current.scope === 'shared' ? 'badge-shared' : 'badge-program'], text: current.scope === 'shared' ? 'Shared' : 'Program' }),
      h('span', { class: 'badge', text: current.mode === 'always' ? 'Always' : 'Reference' }),
      current.enabled === false ? h('span', { class: 'badge badge-off', text: 'Disabled' }) : null);
    const chars = textarea.value.length;
    edFoot.textContent = `${chars.toLocaleString()} chars${current.mode === 'always' ? ' · counts against the always-on budget' : ''}${
      current.name === 'MEMORY.md' && current.scope === 'program' ? ' · the program rewrites this file as it learns' : ''} · Ctrl+S saves${
      current.stale && dirty ? ' · changed on the grid since you started editing; saving replaces that version' : ''}`;
  }

  /**
   * The open file changed on the server (the program rewrote MEMORY.md, another tab saved): bring
   * the editor up to date, but only if the user has not typed in the meantime. The check is
   * made after the response arrives, because the request takes long enough to type in.
   */
  async function refreshOpen(meta) {
    const target = current;
    if (!target || target.refreshing) return;
    target.refreshing = true;
    let res;
    try {
      res = await api.get(fileUrl(target.scope, target.name));
    } catch {
      return; // quiet: the next list load tries again
    } finally {
      target.refreshing = false;
    }
    if (destroyed || current !== target) return; // another file was opened meanwhile
    const content = res?.content ?? '';
    target.mode = res?.mode || meta.mode || target.mode;
    target.enabled = res?.enabled ?? meta.enabled ?? target.enabled;
    if (textarea.value !== target.original) {
      // The user is typing: never touch their text or the caret. updatedAt is left as it was,
      // so a later list load (once the editor is clean again) retries the refresh.
      if (content !== target.original) target.stale = true;
      renderEditorHead();
      return;
    }
    target.updatedAt = res?.updated_at ?? meta.updated_at;
    target.stale = false;
    if (content !== target.original) {
      const { selectionStart, selectionEnd, scrollTop } = textarea;
      target.original = content;
      textarea.value = content;
      textarea.setSelectionRange(Math.min(selectionStart, content.length), Math.min(selectionEnd, content.length));
      textarea.scrollTop = scrollTop;
      if (layout !== 'edit') setMarkdown(preview, content);
    }
    renderEditorHead();
  }

  /** Open a file in the editor (user-initiated; the caller has dealt with unsaved changes). */
  async function openFile(scopeName, name) {
    const seq = ++openSeq;
    try {
      const res = await api.get(fileUrl(scopeName, name));
      // Two quick clicks: responses can arrive in either order, only the last click counts.
      if (destroyed || seq !== openSeq) return;
      const meta = files.find((f) => keyOf(f) === `${scopeName}/${name}`);
      const content = res?.content ?? '';
      current = {
        scope: scopeName, name, original: content, mode: res?.mode || meta?.mode || 'reference',
        enabled: res?.enabled ?? meta?.enabled ?? true, updatedAt: res?.updated_at ?? meta?.updated_at,
        savedPending: false, stale: false,
      };
      if (textarea.value !== content) textarea.value = content;
      if (layout !== 'edit') setMarkdown(preview, content);
      renderPlaceholder();
      renderEditorHead();
      renderList();
      textarea.scrollTop = 0;
    } catch (err) {
      if (destroyed || seq !== openSeq) return;
      toastError(err, `Could not open ${name}`);
    }
  }

  async function confirmDiscard() {
    if (!isDirty()) return true;
    return confirmDialog({
      title: 'Unsaved changes',
      message: `Discard your changes to ${current.name}?`,
      confirmLabel: 'Discard',
      cancelLabel: 'Keep editing',
      danger: true,
    });
  }

  async function select(scopeName, name) {
    if (current && current.scope === scopeName && current.name === name) return;
    if (!(await confirmDiscard())) return;
    await openFile(scopeName, name);
  }

  async function save() {
    if (!current || !isDirty()) return;
    const target = current;
    const content = textarea.value;
    try {
      const res = await busy(saveBtn, () => api.put(fileUrl(target.scope, target.name), { content }));
      // The server now holds exactly `content`. Whatever was typed while the request was in
      // flight stays in the textarea and simply makes the editor dirty again.
      target.original = content;
      target.stale = false;
      // Take the new timestamp from the reply, so the list load below sees nothing to
      // refresh. A server that does not send one: the next list load adopts its timestamp.
      if (typeof res?.updated_at === 'string') target.updatedAt = res.updated_at;
      else target.savedPending = true;
      if (current === target) renderEditorHead();
      toast(`${target.name} saved.`, { kind: 'ok' });
      await loadList();
    } catch (err) {
      toastError(err, 'Save failed');
      renderEditorHead();
    }
  }

  async function patch(file, change, control) {
    const scopeName = file.scope === 'shared' ? 'shared' : 'program';
    control.disabled = true;
    try {
      await api.put(fileUrl(scopeName, file.name), change);
      await loadList();
    } catch (err) {
      toastError(err, `Could not update ${file.name}`);
      renderList();
    }
  }

  async function chooseAudience(file) {
    const saved = await editAudience({
      itemName: file.name,
      audience: file.audience ?? null,
      save: (audience) => api.put(`/api/brain/shared/${encodeURIComponent(file.name)}/audience`, { audience }),
    });
    if (saved === undefined || destroyed) return;
    toast(`${file.name}: sharing saved.`, { kind: 'ok' });
    await loadList();
  }

  async function remove(file) {
    const scopeName = file.scope === 'shared' ? 'shared' : 'program';
    const yes = await confirmDialog({
      title: 'Delete brain file',
      message: `Delete ${file.name}?`,
      detail: scopeName === 'shared' ? 'This shared file is removed for every program it is shared with.' : 'This cannot be undone.',
      confirmLabel: 'Delete',
      danger: true,
    });
    if (!yes) return;
    try {
      await api.del(fileUrl(scopeName, file.name));
      if (current && current.scope === scopeName && current.name === file.name) {
        openSeq += 1; // an open of this file still in flight must not bring it back
        current = null;
        textarea.value = '';
      }
      await loadList();
      toast(`${file.name} deleted.`, { kind: 'ok' });
    } catch (err) {
      toastError(err, 'Delete failed');
    }
  }

  async function newFile() {
    const raw = await promptDialog({
      title: 'New brain file',
      message: uploadScope === 'shared' ? 'Shared file: every program gets it until you choose programs under "Shared with".' : 'A markdown file for this program.',
      label: 'File name',
      placeholder: 'PLAYBOOK.md',
      confirmLabel: 'Create',
      validate: (value) => {
        const name = brainName(value);
        if (!name || !BRAIN_NAME_RE.test(name)) return 'Use letters, digits, spaces, dots, dashes; ends in .md.';
        if (files.some((f) => keyOf(f) === `${uploadScope}/${name}`)) return 'A file with that name already exists.';
        return '';
      },
    });
    if (!raw) return;
    if (!(await confirmDiscard())) return;
    const name = brainName(raw);
    const title = name.replace(/\.md$/, '');
    try {
      await api.put(fileUrl(uploadScope, name), { content: `# ${title}\n\n` });
      await loadList();
      await openFile(uploadScope, name);
      textarea.focus();
      textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    } catch (err) {
      toastError(err, 'Could not create the file');
    }
  }

  async function reviewStructure(btn) {
    try {
      await busy(btn, () => api.post(`/api/programs/${id}/brain/review`, {}));
    } catch (err) {
      toastError(err, 'Could not start the review');
      return;
    }
    toast('Brain structure review started.', { kind: 'ok' });
    if (ctx && ctx.navigate) ctx.navigate({ view: 'program', programId: id, tab: 'chat' });
  }

  async function uploadFiles(list) {
    const target = uploadScope;
    const jobs = [];
    const zips = [];
    const skipped = [];
    for (const file of list) {
      const name = brainName(file.name);
      if (isZip(file)) {
        if (file.size > MAX_ZIP) skipped.push(`${file.name} (${ZIP_TOO_BIG})`);
        else zips.push(file);
      } else if (!name || !BRAIN_NAME_RE.test(name)) skipped.push(`${file.name} (bad name)`);
      else if (file.size > MAX_UPLOAD) skipped.push(`${file.name} (over 1 MB)`);
      else jobs.push({ file, name });
    }
    const clashes = jobs.filter((j) => files.some((f) => keyOf(f) === `${target}/${j.name}`));
    if (clashes.length) {
      const yes = await confirmDialog({
        title: 'Replace existing files',
        message: `${clashes.length} file${clashes.length === 1 ? '' : 's'} already exist${clashes.length === 1 ? 's' : ''}: ${clashes.map((c) => c.name).join(', ')}`,
        detail: 'Their content will be replaced by the uploads.',
        confirmLabel: 'Replace',
        danger: true,
      });
      if (!yes) return;
    }
    drop.classList.add('is-busy');
    let done = 0;
    for (const job of jobs) {
      try {
        const content = await readFileText(job.file);
        await api.put(fileUrl(target, job.name), { content });
        done += 1;
      } catch (err) {
        skipped.push(`${job.file.name} (${errorText(err)})`);
      }
    }
    for (const file of zips) {
      // The grid unpacks the archive itself and never replaces an existing file.
      try {
        reportImport(await importZip(target === 'shared' ? null : id, file), file.name);
      } catch (err) {
        skipped.push(`${file.name} (${errorText(err)})`);
      }
    }
    drop.classList.remove('is-busy');
    if (done) toast(`${done} file${done === 1 ? '' : 's'} added to the ${target === 'shared' ? 'shared' : 'program'} brain.`, { kind: 'ok' });
    if (skipped.length) toast(`Skipped: ${skipped.join('; ')}`, { kind: 'error', timeout: 12000 });
    await loadList();
  }

  // --- events ---
  const renderPreviewSoon = debounce(() => {
    if (layout !== 'edit' && !destroyed) setMarkdown(preview, textarea.value);
  }, 150);
  textarea.addEventListener('input', () => {
    renderEditorHead();
    renderPreviewSoon();
  });
  textarea.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
      e.preventDefault();
      save();
    }
  });
  picker.addEventListener('change', () => {
    const chosen = Array.from(picker.files || []);
    picker.value = '';
    if (chosen.length) uploadFiles(chosen);
  });
  dropZone(root, uploadFiles);
  const beforeUnload = (e) => {
    if (isDirty()) {
      e.preventDefault();
      e.returnValue = '';
    }
  };
  window.addEventListener('beforeunload', beforeUnload);
  subs.on('brain', ({ program_id: changed }) => {
    if (changed == null || changed === id) reloadSoon();
  });

  renderMeter();
  renderPlaceholder();
  loadList();

  return {
    canLeave: confirmDiscard,
    destroy() {
      destroyed = true;
      subs.dispose();
      window.removeEventListener('beforeunload', beforeUnload);
      root.remove();
    },
  };
}
