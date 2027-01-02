// Settings > Snapshots and the Snapshots tab of a program (SPEC section 13.3): keep the files, and go back.

import { api } from '../api.js';
import { h, ago, button, bytes, debounce, fullTime, icon, replace } from '../dom.js';
import { act, confirmDialog, openModal, promptDialog, toast } from '../modal.js';
import { field } from '../forms.js';
import { getProgram, scope } from '../store.js';
import { empty, keepPlace, loaded, page, resultLine, toggle } from './common.js';

const KINDS = { auto: ['Automatic', 'badge-memory'], manual: ['Made by you', 'badge-user'], safety: ['Before going back', 'badge-pin'] };
const count = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

function autoSwitch(settings) {
  return toggle({
    title: 'Automatic snapshots',
    hint: 'Before a program does something risky with its files, Cybertron keeps a copy of them.',
    info: [
      'A snapshot is taken before the first risky step of each piece of work, such as a command that changes or deletes files, and again before later steps that can destroy something. You can then go back to it with one tap.',
      'It takes a moment, and some disk space on the grid. Only what has changed is stored again. The oldest automatic snapshots make room for new ones. It covers the home folder of the program, and not what a program with sudo changes elsewhere.',
      'To undo it, switch it off. The snapshots that exist stay until you delete them.',
    ],
    value: settings.auto,
    confirm: { title: 'Turn on automatic snapshots?', message: 'Before risky steps, a copy of what has changed in the files of the program is kept on this grid. That takes some disk space and a moment each time.' },
    save: (on) => api.put('/api/admin/snapshots/settings', { auto: on }),
  });
}

function fileList(title, files, total) {
  if (!total) return null;
  return h('details', { class: 'advanced' }, h('summary', { text: `${title}: ${count(total, 'file')}` }),
    h('ul', { class: 'snap-files mono' }, files.map((name) => h('li', { text: name })), total > files.length ? h('li', { class: 'hint', text: `and ${total - files.length} more` }) : null));
}

/** Going back when the present files cannot be kept. */
async function dropAndGo(program, snap, run) {
  if (await confirmDialog({ title: 'Go back without keeping the files of now?',
    message: `Everything ${program.name} has made or changed since ${fullTime(snap.at)} is deleted for good. This cannot be undone. If the program is working, it is stopped first.`,
    confirmLabel: 'Delete and go back', danger: true })) await run();
}

/** What would change, and the question. */
async function askRestore(program, snap, onStarted) {
  const shown = h('div', { class: 'stack', role: 'status' }, h('p', { class: 'hint', text: 'Comparing the files…' }));
  const go = button('Go back to this', { icon: 'reset', cls: 'primary', disabled: true });
  const cancel = button('Cancel', { cls: 'ghost', onClick: () => modal.close() });
  const modal = openModal({
    title: 'Go back to this snapshot?',
    body: h('div', { class: 'stack' },
      h('p', { text: `The files of ${program.name} go back to how they were on ${fullTime(snap.at)}.` }), shown,
      h('p', { class: 'hint', text: 'The files as they are now are kept in a snapshot first, so you can undo this. The desktop of the program restarts, which closes its open windows. Messages and memory stay as they are.' })),
    actions: [cancel, go],
  });
  let working = false;
  const start = async (keep) => {
    await api.post(`/api/admin/snapshots/${program.id}/${snap.id}/restore`, { stop: working, keep });
    modal.close();
    onStarted();
  };
  try {
    const data = await api.get(`/api/admin/snapshots/${program.id}/${snap.id}/changes`);
    working = data.working;
    const none = !data.back && !data.changed && !data.gone;
    replace(shown, none ? h('p', { text: 'The files are the same as in this snapshot. There is nothing to go back to.' }) : [
      fileList('Come back', data.back_files, data.back), fileList('Change back to the old contents', data.changed_files, data.changed),
      fileList('Made since then, and removed', data.gone_files, data.gone)],
    working && !none ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: `${program.name} is working right now. It will be stopped first.` })) : null);
    if (working && !none) go.querySelector('.btn-label').textContent = 'Stop it and go back';
    go.disabled = none;
  } catch (err) {
    // Too many or too large files must not be able to block the way back.
    working = true;
    const without = button('Go back without keeping them', { cls: 'danger', onClick: () => dropAndGo(program, snap, () => act(without, () => start(false))) });
    replace(shown, resultLine('error', 'The files could not be compared', err.message),
      h('p', { text: 'You can still go back. The files as they are now are then not kept, because they cannot be.' }), h('div', null, without));
    return;
  }
  go.addEventListener('click', () => act(go, () => start(true)));
}

/** The list for one program. Returns {node, destroy}. */
function programCard(programId) {
  const live = scope();
  let alive = true;
  let timer = 0;
  const program = () => getProgram(programId) || { id: programId, name: 'this program' };
  const status = h('div', { role: 'status' });
  const list = h('ul', { class: 'snap-list' });
  const none = empty('No snapshots yet. The first is made before this program does something risky, or when you make one.');
  const used = h('p', { class: 'hint' });
  const make = button('Make a snapshot', { icon: 'plus', onClick: async () => {
    const name = await promptDialog({ title: 'Make a snapshot', message: `Keeps the files of ${program().name} as they are now.`, label: 'Name', value: 'My snapshot', confirmLabel: 'Make it' });
    if (name === null) return;
    await act(make, async () => {
      await api.post(`/api/admin/snapshots/${programId}`, { name });
      toast('Snapshot made.', { kind: 'ok' });
      await read();
    });
  } });

  function row(snap) {
    const [label, cls] = KINDS[snap.kind] || KINDS.auto;
    const remove = button('Delete', { icon: 'trash', cls: 'ghost danger small', title: `Delete the snapshot of ${fullTime(snap.at)}`, onClick: async () => {
      if (!(await confirmDialog({ title: 'Delete this snapshot?', message: `You can then no longer go back to ${fullTime(snap.at)}.`, confirmLabel: 'Delete', danger: true }))) return;
      await act(remove, () => api.del(`/api/admin/snapshots/${programId}/${snap.id}`));
      await read();
    } });
    return h('li', { class: 'snap-item', 'data-key': snap.id },
      h('div', { class: 'snap-words' }, h('p', { class: 'snap-why', text: snap.why || label }),
        h('p', { class: 'snap-tags' }, h('span', { class: ['badge', cls], text: label }),
          h('span', { class: 'hint', title: fullTime(snap.at), text: `${ago(snap.at)}, ${count(snap.files, 'file')}, ${bytes(snap.size)}` }),
          snap.left_out ? h('span', { class: 'hint', text: `${count(snap.left_out, 'item')} left out (too large, or not readable)` }) : null)),
      h('div', { class: 'snap-actions' }, button('Go back', { icon: 'reset', cls: 'small', title: `Go back to ${fullTime(snap.at)}`, onClick: () => askRestore(program(), snap, read) }), remove));
  }

  function withoutKeeping(data) {
    const snap = data.snapshots.find((s) => s.id === data.result.id);
    const go = button('Go back without keeping the files of now', { cls: 'danger small', onClick: () => dropAndGo(program(), snap, () => act(go, async () => {
      await api.post(`/api/admin/snapshots/${programId}/${snap.id}/restore`, { stop: true, keep: false });
      await read();
    })) });
    return h('div', null, go);
  }

  let turn = 0;
  let restoring = false;
  const poll = () => {
    clearTimeout(timer);
    if (alive) timer = setTimeout(() => read().catch(() => {}), 1500);
  };
  async function read() {
    const mine = ++turn;
    clearTimeout(timer);
    let data;
    try {
      data = await api.get(`/api/admin/snapshots/${programId}`);
    } catch (err) {
      if (restoring && mine === turn) poll(); // one lost answer must not leave "being put back" on the page
      throw err;
    }
    if (!alive || mine !== turn) return data;
    restoring = data.restoring;
    make.disabled = data.restoring;
    if (data.restoring) {
      replace(status, h('div', { class: 'callout' }, icon('reset'), h('p', { text: 'The files are being put back. The program waits until this is done.' })));
      replace(list);
      none.hidden = true;
      poll(); // the event can be missed
      return data;
    }
    const finish = button('Finish it', { cls: 'small', onClick: () => act(finish, async () => {
      await api.post(`/api/admin/snapshots/${programId}/${data.unfinished}/restore`, { stop: true });
      await read();
    }) });
    replace(status, data.unfinished ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('div', null,
      h('p', { text: 'Going back was cut off before it was done, so the files are a mixture of old and new.' }),
      h('p', { text: 'The program does not work until this is finished, or until you go back to another snapshot.' }), finish)) : data.result ? resultLine(data.result.ok && !data.result.failed ? 'ok' : data.result.ok ? 'warn' : 'error', data.result.ok ? 'Done' : 'That did not work', data.result.text) : null,
    !data.unfinished && data.result && !data.result.ok && data.snapshots.some((s) => s.id === data.result.id) ? withoutKeeping(data) : null);
    keepPlace(list, () => replace(list, data.snapshots.map(row)));
    none.hidden = data.snapshots.length > 0;
    used.textContent = `Snapshots of this program use ${bytes(data.bytes)} of at most ${bytes(data.settings.max_mb * 1024 * 1024)}.`;
    return data;
  }
  live.on('admin.snapshots', debounce((event) => {
    if (alive && (event?.program_id == null || event.program_id === Number(programId))) read().catch(() => {});
  }, 200));
  const slot = h('div', { class: 'stack' });
  const node = h('section', { class: 'card stack' }, h('div', { class: 'section-head' }, h('div', null, h('h2', { text: 'Snapshots' }), used), make), status, slot);
  loaded(slot, read, () => [list, none], () => alive);
  return {
    node,
    destroy() {
      alive = false;
      clearTimeout(timer);
      live.dispose();
    },
  };
}

export function mountSnapshots(container) {
  const live = scope();
  let alive = true;
  let open = null;
  const slot = h('div', { class: 'stack' });
  const rows = h('ul', { class: 'snap-list' });
  const detail = h('div', { class: 'snap-detail' });

  function show(id) {
    open?.destroy();
    open = programCard(id);
    replace(detail, h('h2', { class: 'snap-program', tabindex: '-1', text: getProgram(id)?.name || '' }), open.node);
    detail.firstElementChild.focus();
  }
  const draw = (data) => {
    keepPlace(rows, () => replace(rows, data.programs.map((p) => h('li', { class: 'snap-item', 'data-key': p.id },
      h('div', { class: 'snap-words' }, h('p', { class: 'snap-why', text: p.name }),
        h('p', { class: ['hint', p.error ? 'snap-error' : ''], text: p.error || (p.count ? `${count(p.count, 'snapshot')}, ${bytes(p.bytes)}, newest ${ago(p.newest)}` : 'No snapshots yet') })),
      h('div', { class: 'snap-actions' }, button('Open', { cls: 'small', title: `Snapshots of ${p.name}`, onClick: () => show(p.id) }))))));
  };
  const read = () => api.get('/api/admin/snapshots');
  replace(container, page('Snapshots', 'Go back to how the files of a program were before something went wrong.', slot));
  loaded(slot, read, (data) => {
    const auto = autoSwitch(data.settings);
    const size = h('input', { type: 'number', min: String(data.limits.min_mb), max: String(data.limits.max_mb), step: '1', value: String(data.settings.max_mb), required: true });
    const save = button('Save', { cls: 'small', type: 'submit' });
    const form = h('form', { class: 'snap-size' }, field('Space for the snapshots of one program (MB)', size, { hint: 'When it is full, the oldest automatic ones are deleted. Yours are never deleted by themselves.' }), save);
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      act(save, () => api.put('/api/admin/snapshots/settings', { max_mb: Number(size.value) }), { success: 'Saved.' });
    });
    draw(data);
    return [h('section', { class: 'card stack' }, auto.node, form),
      h('section', { class: 'card stack' }, h('h2', { text: 'Programs' }), data.programs.length ? rows : empty('There are no programs yet.')), detail];
  }, () => alive);
  live.on('admin.snapshots', debounce(() => {
    if (alive) read().then((data) => alive && draw(data), () => {});
  }, 500));
  return {
    destroy() {
      alive = false;
      open?.destroy();
      live.dispose();
      replace(container);
    },
  };
}

/** The same for one program: its tab in the program view. */
export function mountProgramSnapshots(container, programId) {
  const card = programCard(programId);
  replace(container, page('Snapshots', 'Go back to how the files of this program were before something went wrong.', card.node));
  return {
    programId,
    destroy() {
      card.destroy();
      replace(container);
    },
  };
}
