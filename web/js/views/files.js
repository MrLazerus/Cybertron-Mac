// Files tab: browse the program's home, download, upload to ~/.cybertron/inbox (SPEC §5).

import { api, withQuery, upload, errorText, sessionKey, download } from '../api.js';
import { add, h, button, icon, clear, replace, bytes, relTime, fullTime, dropZone } from '../dom.js';
import { getProgram } from '../store.js';
import { toast, toastError } from '../modal.js';

const MAX_UPLOAD = 200 * 1024 * 1024;

const joinPath = (dir, name) => (dir.endsWith('/') ? `${dir}${name}` : `${dir}/${name}`);
const parentOf = (path) => {
  const trimmed = path.replace(/\/+$/, '');
  const cut = trimmed.lastIndexOf('/');
  if (cut <= 0) return '/';
  return trimmed.slice(0, cut);
};
function mtimeIso(value) {
  if (value == null) return null;
  if (typeof value === 'number') return new Date(value * 1000).toISOString();
  return String(value);
}

export function mountFiles(container, programId) {
  const id = Number(programId);
  let home = null; // absolute path of the first listing (the program's home)
  let path = ''; // '' asks the server for the default (home)
  let destroyed = false;
  let loadToken = 0;

  const crumbs = h('nav', { class: 'crumbs', 'aria-label': 'Path' });
  const picker = h('input', { type: 'file', multiple: true, hidden: true });
  const uploadBtn = button('Upload', { icon: 'upload', onClick: () => picker.click() });
  const refreshBtn = button('Refresh', { icon: 'restart', iconOnly: true, cls: 'ghost', onClick: () => load() });
  const inboxBtn = button('Inbox', { icon: 'download', cls: 'ghost', title: 'Open ~/.cybertron/inbox, where uploads land', onClick: () => openInbox() });
  const body = h('div', { class: 'files-body' });
  const uploads = h('div', { class: 'uploads', hidden: true });
  const dropHint = h('div', { class: 'drop-veil' }, icon('upload', 'big'), h('p', { text: 'Drop to upload to the program\'s inbox' }));
  const root = h('section', { class: 'files' },
    h('header', { class: 'files-bar' }, crumbs, h('span', { class: 'spacer' }), inboxBtn, uploadBtn, refreshBtn, picker),
    uploads, body, dropHint);
  add(container, root);

  function renderCrumbs(current) {
    clear(crumbs);
    const go = (target, label, isLast) => h('button', {
      type: 'button', class: ['crumb', isLast ? 'is-last' : ''], text: label, disabled: isLast,
      onClick: () => navigate(target),
    });
    let rest = current;
    const parts = [];
    if (home && (current === home || current.startsWith(`${home}/`))) {
      parts.push([home, '~']);
      rest = current.slice(home.length);
      let acc = home;
      for (const seg of rest.split('/').filter(Boolean)) {
        acc = joinPath(acc, seg);
        parts.push([acc, seg]);
      }
    } else {
      parts.push(['/', '/']);
      let acc = '';
      for (const seg of current.split('/').filter(Boolean)) {
        acc = `${acc}/${seg}`;
        parts.push([acc, seg]);
      }
    }
    parts.forEach(([target, label], index) => {
      if (index) add(crumbs, h('span', { class: 'crumb-sep', 'aria-hidden': 'true', text: '/' }));
      add(crumbs, go(target, label, index === parts.length - 1));
    });
  }

  function renderEntries(current, entries) {
    const sorted = entries.slice().sort((a, b) => (a.type === b.type ? a.name.localeCompare(b.name) : a.type === 'dir' ? -1 : 1));
    const rows = [];
    // Listings are confined to the program's home; there is nothing to go up to from there.
    if (current !== '/' && current !== home) {
      rows.push(h('tr', { class: 'file-row' },
        h('td', { colspan: 4 }, h('button', { type: 'button', class: 'file-link', onClick: () => navigate(parentOf(current)) },
          icon('folder'), h('span', { text: '..' })))));
    }
    for (const entry of sorted) {
      const full = joinPath(current, entry.name);
      const isDir = entry.type === 'dir';
      const fileUrl = withQuery(`/api/programs/${id}/file`, { path: full });
      // A link cannot send the session-key header: the click fetches a one-time ticket and
      // then starts the download. (Without a key the plain link works as it is.)
      const onDownload = (e) => {
        if (!sessionKey()) return;
        e.preventDefault();
        download(fileUrl, entry.name).catch((err) => toastError(err, `Could not download ${entry.name}`));
      };
      const iso = mtimeIso(entry.mtime);
      const nameCell = isDir
        ? h('button', { type: 'button', class: 'file-link', onClick: () => navigate(full) }, icon('folder'), h('span', { text: entry.name }))
        : h('a', { class: 'file-link', href: fileUrl, download: entry.name, title: `Download ${entry.name}`, onClick: onDownload },
          icon('file'), h('span', { text: entry.name }));
      rows.push(h('tr', { class: ['file-row', isDir ? 'is-dir' : ''] },
        h('td', { class: 'file-name' }, nameCell),
        h('td', { class: 'file-size', text: isDir ? '—' : bytes(entry.size) }),
        h('td', { class: 'file-time', text: relTime(iso), title: fullTime(iso) }),
        h('td', { class: 'file-act' }, isDir ? null : h('a', {
          class: 'icon-link', href: fileUrl, download: entry.name, onClick: onDownload,
          'aria-label': `Download ${entry.name}`, title: 'Download',
        }, icon('download')))));
    }
    if (!sorted.length) {
      rows.push(h('tr', null, h('td', { colspan: 4, class: 'empty file-empty', text: 'This folder is empty' })));
    }
    replace(body, h('table', { class: 'file-table' },
      h('thead', null, h('tr', null,
        h('th', { text: 'Name' }), h('th', { class: 'file-size', text: 'Size' }), h('th', { class: 'file-time', text: 'Modified' }), h('th', { class: 'file-act' }, h('span', { class: 'sr-only', text: 'Actions' })))),
      h('tbody', null, rows)));
  }

  async function load() {
    const token = (loadToken += 1);
    if (!body.firstChild) replace(body, h('div', { class: 'state-block' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Reading files…' })));
    root.classList.add('is-loading');
    try {
      const res = await api.get(withQuery(`/api/programs/${id}/files`, { path }));
      if (destroyed || token !== loadToken) return;
      const current = res?.path || path || '/';
      if (home == null) home = typeof res?.home === 'string' && res.home ? res.home : current;
      path = current;
      renderCrumbs(current);
      renderEntries(current, Array.isArray(res?.entries) ? res.entries : []);
    } catch (err) {
      if (destroyed || token !== loadToken) return;
      const program = getProgram(id);
      const down = err.status === 503 || err.status === 502;
      replace(body, h('div', { class: 'state-block is-error' }, icon(down ? 'monitor' : 'warn', 'big'),
        h('h2', { text: down ? 'Desktop is not running' : 'Could not read this folder' }),
        h('p', { class: 'muted', text: down
          ? `${program?.name || 'The program'}'s files are reachable only while its desktop is up.`
          : errorText(err) }),
        h('div', { class: 'state-actions' },
          button('Retry', { icon: 'restart', onClick: () => load() }),
          home && path !== home ? button('Go home', { cls: 'ghost', onClick: () => navigate(home) }) : null)));
    } finally {
      root.classList.remove('is-loading');
    }
  }

  function navigate(target) {
    path = target;
    load();
  }

  function openInbox(known = null) {
    if (known) navigate(known);
    else if (home) navigate(joinPath(home, '.cybertron/inbox'));
    else toast('The home folder is not loaded yet.', { kind: 'info' });
  }

  function uploadRow(file) {
    const bar = h('progress', { max: 100, value: 0 });
    const state = h('span', { class: 'muted small', text: 'Queued' });
    const abort = new AbortController();
    const cancel = button('Cancel upload', { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => abort.abort() });
    const row = h('div', { class: 'upload-row' }, icon('file'),
      h('span', { class: 'upload-name', text: file.name }), h('span', { class: 'muted small', text: bytes(file.size) }), bar, state, cancel);
    add(uploads, row);
    uploads.hidden = false;
    return { row, bar, state, abort, cancel };
  }

  async function uploadFiles(files) {
    let lastDir = null;
    let done = 0;
    const jobs = files.map((file) => ({ file, ui: uploadRow(file) }));
    for (const { file, ui } of jobs) {
      if (destroyed) return;
      if (ui.abort.signal.aborted) {
        ui.state.textContent = 'Cancelled';
        continue;
      }
      if (file.size > MAX_UPLOAD) {
        ui.state.textContent = 'Over 200 MB';
        ui.row.classList.add('is-error');
        ui.cancel.remove();
        continue;
      }
      ui.state.textContent = 'Uploading';
      try {
        // A bare file name lands in the default directory, ~/.cybertron/inbox.
        const res = await upload(withQuery(`/api/programs/${id}/file`, { path: file.name }), file, {
          signal: ui.abort.signal,
          onProgress: (ratio) => {
            ui.bar.value = Math.round(ratio * 100);
          },
        });
        ui.bar.value = 100;
        ui.state.textContent = 'Done';
        ui.row.classList.add('is-done');
        done += 1;
        if (res && typeof res.path === 'string' && res.path.includes('/')) lastDir = parentOf(res.path);
      } catch (err) {
        ui.state.textContent = err.name === 'AbortError' ? 'Cancelled' : errorText(err);
        ui.row.classList.add('is-error');
      }
      ui.cancel.remove();
    }
    if (done) {
      toast(`${done} file${done === 1 ? '' : 's'} uploaded to the program's inbox (~/.cybertron/inbox).`, {
        kind: 'ok',
        action: { label: 'Open inbox', onClick: () => openInbox(lastDir) },
      });
      load();
    }
    window.setTimeout(() => {
      for (const { ui } of jobs) if (ui.row.classList.contains('is-done')) ui.row.remove();
      if (!uploads.children.length) uploads.hidden = true;
    }, 4000);
  }

  picker.addEventListener('change', () => {
    const chosen = Array.from(picker.files || []);
    picker.value = '';
    if (chosen.length) uploadFiles(chosen);
  });
  dropZone(root, uploadFiles);

  load();

  return {
    destroy() {
      destroyed = true;
      root.remove();
    },
  };
}
