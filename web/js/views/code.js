// Code tab: coding sessions of a program. Files on the left, the file or its changes in the middle,
// the conversation with the coding agent on the right (SPEC "Deviations", Code tab).

import { api, errorText, withQuery } from '../api.js';
import { add, busy, button, clear, h, icon, replace, storage } from '../dom.js';
import { getProgram, scope, state } from '../store.js';
import { toastError } from '../modal.js';
import { createThread, folderName, isActive, sessionTitle, shortCount, statusLine } from '../code-model.js';
import { growCodeMessage, renderCodeMessage } from '../code-view.js';
import { createFiles } from '../code-files.js';
import { historyDialog, modeButtons, modelDialog, newSessionDialog, rulesDialog } from '../code-dialogs.js';

const STICK_PX = 60;
const HEAL_MS = 400; // before the session is loaded again because a piece of text is missing
const drafts = new Map(); // session id → text not sent yet
const MODEL_CODES = new Set(['context_unknown', 'context_too_small', 'no_model']);

export function mountCode(container, programId, ctx) {
  const id = Number(programId);
  const base = `/api/programs/${id}/code`;
  const subs = scope();
  const lastKey = `code.session.${id}`;
  let overview = null;
  let sessions = [];
  let session = null;
  let thread = createThread();
  let loadTurn = 0;
  let changesTurn = 0; // of the list of changes: a late answer does not replace a newer one
  let destroyed = false;
  let history = null;
  let healTimer = 0;
  const elements = new Map(); // message id → element
  const drawn = new Map(); // message id → the message it shows
  const dirty = new Set(); // messages that grew since the last frame
  let frame = 0;
  let stick = true;
  let opening = false; // a dialog is on its way

  const openSettings = () => ctx.openSettings('providers');
  /** A dialog that loads something first: a second click meanwhile must not open another one. */
  const single = (fn) => async (...args) => {
    if (opening) return false;
    opening = true;
    try {
      return await fn(...args);
    } finally {
      opening = false;
    }
  };
  const one = (sid) => `${base}/sessions/${sid}`;

  // --- the bar -------------------------------------------------------------------------------
  const titleEl = h('span', { class: 'code-title-text' });
  const historyBtn = h('button', { type: 'button', class: 'ghost code-title', 'aria-haspopup': 'dialog', title: 'All coding sessions', onClick: () => openHistory() }, icon('clock'), titleEl);
  const newBtn = button('New session', { icon: 'plus', cls: 'code-new', title: 'New session', onClick: () => newSession() });
  const modes = modeButtons(() => session?.mode, (mode) => setMode(mode));
  const modeSeg = h('div', { class: 'seg seg-sm', role: 'group', 'aria-label': 'Mode' }, modes.all);
  const modelText = h('span', { class: 'code-model-name' });
  const modelBtn = h('button', { type: 'button', class: 'ghost code-model-btn', 'aria-haspopup': 'dialog', title: 'The model of this session', onClick: () => pickModel() }, icon('bolt'), modelText);
  const rulesBtn = button('Rules', { icon: 'shield', cls: 'ghost code-rules-btn', title: 'What the agent may do without asking', onClick: () => openRules() });
  rulesBtn.setAttribute('aria-haspopup', 'dialog');
  // Their words are hidden where it is narrow.
  newBtn.setAttribute('aria-label', 'New session');
  rulesBtn.setAttribute('aria-label', 'Rules');
  // On a narrow screen one half is shown at a time.
  const halves = {
    talk: h('button', { type: 'button', text: 'Agent', onClick: () => showHalf('talk') }),
    files: h('button', { type: 'button', text: 'Files', onClick: () => showHalf('files') }),
  };
  const halfSeg = h('div', { class: 'seg seg-sm code-halves', role: 'group', 'aria-label': 'What to show' }, halves.talk, halves.files);
  const bar = h('header', { class: 'code-bar' }, historyBtn, newBtn, h('span', { class: 'spacer' }), modeSeg, modelBtn, rulesBtn, halfSeg);

  // --- the conversation -----------------------------------------------------------------------------
  const top = h('div', { class: 'timeline-top' });
  const items = h('div', { class: 'timeline-items' });
  const scroller = h('div', { class: 'timeline code-timeline', tabIndex: 0, role: 'log', 'aria-label': 'Conversation with the coding agent' }, top, items);
  const overlay = h('div', { class: 'timeline-state', hidden: true });
  const jump = button('Latest', { icon: 'download', cls: 'jump-latest small', onClick: () => toBottom(true) });
  jump.hidden = true;
  const todos = h('details', { class: 'code-todos', hidden: true });
  const status = h('div', { class: 'status-line', hidden: true, 'aria-live': 'polite' });
  const input = h('textarea', { class: 'composer-input', rows: 1, maxlength: 100000, placeholder: 'What should be built, fixed or explained?', 'aria-label': 'Message to the coding agent' });
  const sendBtn = button('Send', { icon: 'send', cls: 'primary', type: 'submit' });
  const stopBtn = button('Stop', { icon: 'stop', cls: 'warn', onClick: () => stop() });
  const usage = h('span', { class: 'hint code-usage' });
  const form = h('form', { class: 'composer' }, h('div', { class: 'composer-box' }, input, sendBtn),
    h('div', { class: 'composer-row' }, h('span', { class: 'hint composer-hint', text: 'Enter sends · Shift+Enter for a new line' }), h('span', { class: 'spacer' }), usage, stopBtn));
  const settingsLink = () => button('Open the program’s settings', { icon: 'settings', onClick: () => ctx.navigate({ view: 'program', programId: id, tab: 'settings' }) });
  const offNote = h('div', { class: 'callout code-off', role: 'note', hidden: true }, icon('info'), h('div', null,
    h('strong', { text: 'Heavy coding is off' }),
    h('p', { text: 'You can read this session, but the agent does not work. Turn on Heavy coding in this program’s settings to go on.' }), settingsLink()));
  const talk = h('section', { class: 'code-talk', 'aria-label': 'Coding agent' }, h('div', { class: 'timeline-wrap' }, scroller, overlay, jump), todos, status, offNote, form);
  const heavy = () => Boolean(overview?.heavy_coding);

  const files = createFiles({ programId: id, session: () => session, onOpen: () => showHalf('files') });
  const main = h('div', { class: 'code-main' }, files.side, files.viewer, talk);
  const root = h('section', { class: 'code' }, bar, main);
  add(container, root);

  function showHalf(name) {
    main.dataset.half = name;
    for (const [key, btn] of Object.entries(halves)) {
      btn.classList.toggle('is-on', key === name);
      btn.setAttribute('aria-pressed', String(key === name));
    }
  }

  // --- scrolling ------------------------------------------------------------------------------------
  function toBottom(force = false) {
    if (force) stick = true;
    if (!stick) return;
    scroller.scrollTop = scroller.scrollHeight;
    jump.hidden = true;
  }
  function grew() {
    if (stick) toBottom();
    else jump.hidden = false;
  }
  scroller.addEventListener('scroll', () => {
    stick = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < STICK_PX;
    if (stick) jump.hidden = true;
  }, { passive: true });
  const watcher = new ResizeObserver(() => {
    if (stick) scroller.scrollTop = scroller.scrollHeight;
  });
  watcher.observe(items);
  watcher.observe(scroller);

  // --- rendering -------------------------------------------------------------------------------------
  const view = () => ({
    session: session || {},
    program: getProgram(id),
    openFile: (path, how) => files.open(path, how),
    approval: (aid) => state.approvals.get(aid) || null,
  });

  function overlayState(...kids) {
    replace(overlay, kids);
    overlay.hidden = !kids.length;
  }

  function renderTop() {
    replace(top, thread.more ? button('Load earlier messages', { cls: 'ghost small', onClick: (e) => loadOlder(e.currentTarget) }) : null);
  }

  function putMessage(message) {
    const old = elements.get(message.id);
    const el = renderCodeMessage(message, view(), old);
    elements.set(message.id, el);
    drawn.set(message.id, message);
    if (old) {
      const active = old.contains(document.activeElement) ? document.activeElement : null;
      old.replaceWith(el);
      // The keyboard focus stays on the same button, or else goes to the card.
      if (active) {
        const same = active.tagName === 'BUTTON' && Array.from(el.querySelectorAll('button')).find((b) => b.textContent === active.textContent);
        (same || el.querySelector('summary, button'))?.focus({ preventScroll: true });
      }
      return;
    }
    const at = thread.list.findIndex((m) => m.id === message.id);
    const next = thread.list.slice(at + 1).map((m) => elements.get(m.id)).find(Boolean);
    items.insertBefore(el, next || null);
  }

  /** keep: the same session again. What has not changed stays as it is, with what the user opened in it. */
  function renderThread({ keep = false } = {}) {
    if (!keep) {
      clear(items);
      elements.clear();
      drawn.clear();
    }
    const ids = new Set(thread.list.map((m) => m.id));
    for (const [mid, el] of Array.from(elements)) {
      if (ids.has(mid)) continue;
      el.remove();
      elements.delete(mid);
      drawn.delete(mid);
    }
    for (const message of thread.list) {
      if (!elements.has(message.id) || JSON.stringify(drawn.get(message.id)) !== JSON.stringify(message)) putMessage(message);
    }
    renderTop();
    renderEmpty();
    toBottom();
  }

  function renderEmpty() {
    if (!overview) return;
    if (!heavy() && !session) {
      overlayState(h('div', { class: 'empty-state' }, icon('terminal', 'big'), h('h2', { text: 'Coding agent' }),
        h('p', { class: 'muted', text: 'An agent for real coding work in this program’s own sandbox. It is off. You turn it on with the switch “Heavy coding” in the program’s settings.' }),
        h('p', { class: 'hint', text: 'You can read and edit the files of the program here either way.' }), settingsLink()));
    } else if (!session) {
      overlayState(h('div', { class: 'empty-state' }, icon('terminal', 'big'), h('h2', { text: 'Coding agent' }),
        h('p', { class: 'muted', text: `An agent for real coding work in ${getProgram(id)?.name || 'this program'}’s own sandbox. It reads and changes files, runs builds and tests, and shows you each step.` }),
        h('p', { class: 'hint', text: 'It uses the models you have set up in Cybertron. Before anything leaves Cybertron, it asks you.' }),
        button('New session', { icon: 'plus', cls: 'primary', onClick: () => newSession() })));
    } else if (!thread.list.length && heavy()) {
      overlayState(h('div', { class: 'empty-state' }, icon('terminal', 'big'), h('h2', { text: session.mode === 'plan' ? 'What should be planned?' : 'What should be done?' }),
        h('p', { class: 'muted', text: `The agent works in ${folderName(session.folder)}.` }),
        h('p', { class: 'hint', text: 'Put lasting instructions, such as how to run the tests, in a file called AGENTS.md in the project folder. The agent reads it at the start.' })));
    } else {
      overlayState();
    }
  }

  function renderSession() {
    titleEl.textContent = session ? sessionTitle(session) : 'Sessions';
    const provider = session && state.providers.find((p) => p.id === session.provider_id);
    modelText.textContent = session ? session.model || 'No model' : '';
    modelBtn.setAttribute('aria-label', session ? `Model: ${session.model || 'none'}${provider ? `, ${provider.name}` : ''}. Change` : 'Model');
    modelBtn.title = session ? `The model of this session: ${session.model || 'none'}` : '';
    modelBtn.hidden = modeSeg.hidden = !session;
    modes.refresh();
    form.hidden = !session || !heavy();
    offNote.hidden = !session || !overview || heavy();
    newBtn.hidden = Boolean(overview) && !heavy();
    const active = isActive(session);
    stopBtn.hidden = !active;
    const hint = active ? 'Write more: the agent reads it after its current step' : 'What should be built, fixed or explained?';
    if (input.placeholder !== hint) {
      input.placeholder = hint;
      grow(); // a longer one may need two lines
    }
    usage.textContent = session && session.prompt_tokens ? `${shortCount(session.prompt_tokens)} tokens read · ${shortCount(session.completion_tokens)} written` : '';
    const line = statusLine(session);
    status.hidden = !line;
    if (line) {
      status.className = `status-line ${line.cls}${line.run ? ' has-tracer' : ''}`;
      if (status.textContent !== line.text) replace(status, h('span', { class: 'dot' }), h('span', { class: 'status-text', text: line.text }));
    }
    renderTodos();
  }

  function renderTodos() {
    const list = session?.todos || [];
    const key = JSON.stringify(list);
    if (todos.dataset.key === key) return;
    if (todos.hidden && list.length) todos.open = true;
    todos.dataset.key = key;
    todos.hidden = !list.length;
    const done = list.filter((t) => t.status === 'done').length;
    const word = { open: 'Open', doing: 'In progress', done: 'Done' };
    replace(todos, h('summary', null, icon('list'), h('span', { text: `Steps: ${done} of ${list.length} done` })),
      h('ol', null, list.map((t) => h('li', { class: `todo-${t.status}` }, icon(t.status === 'done' ? 'check' : t.status === 'doing' ? 'play' : 'stop'),
        h('span', { class: 'sr-only', text: `${word[t.status] || 'Open'}:` }), h('span', { text: t.text })))));
  }

  // --- loading ------------------------------------------------------------------------------------------
  async function loadOverview() {
    overview = await api.get(base);
    sessions = overview.sessions;
    history?.refresh();
    renderSession();
  }

  async function begin() {
    overlayState(h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading…' }));
    try {
      await loadOverview();
      if (destroyed) return;
      const wanted = storage.get(lastKey, null);
      const first = sessions.find((s) => isActive(s)) || sessions.find((s) => s.id === wanted) || sessions[0];
      if (first) await openSession(first.id);
      else {
        renderSession();
        renderEmpty();
      }
    } catch (err) {
      if (!destroyed) overlayState(icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(err) }), button('Try again', { icon: 'restart', onClick: begin }));
    }
  }

  /** Show a session. quiet: it is the one on the screen, and only brought up to date. */
  async function openSession(sid, { quiet = false } = {}) {
    const turn = (loadTurn += 1);
    clearTimeout(healTimer);
    healTimer = 0;
    if (!quiet) {
      keepDraft();
      session = sessions.find((s) => s.id === sid) || null;
      thread = createThread();
      stick = true;
      renderThread();
      renderSession();
      input.value = drafts.get(sid) || '';
      grow();
      files.showSession();
      overlayState(h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading…' }));
      storage.set(lastKey, sid);
    }
    thread.expect();
    const changed = (changesTurn += 1);
    try {
      const res = await api.get(one(sid));
      if (destroyed || turn !== loadTurn) return;
      thread.page(res.messages, res.more);
      takeSession(res.session);
      if (changed === changesTurn) files.setChanges(res.changes);
      renderThread({ keep: quiet });
    } catch (err) {
      if (destroyed || turn !== loadTurn) return;
      thread.fail();
      if (err.status === 404) {
        sessionGone(sid);
      } else if (quiet) {
        toastError(err, 'The session could not be refreshed');
      } else {
        overlayState(icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(err) }), button('Try again', { icon: 'restart', onClick: () => openSession(sid) }));
      }
    }
  }

  async function loadOlder(btn) {
    const mine = thread;
    try {
      const res = await busy(btn, () => api.get(withQuery(one(session.id), { before: thread.list[0].id })));
      if (destroyed || mine !== thread) return;
      const height = scroller.scrollHeight - scroller.scrollTop;
      stick = false;
      for (const message of thread.before(res.messages, res.more).reverse()) putMessage(message);
      renderTop();
      scroller.scrollTop = scroller.scrollHeight - height;
    } catch (err) {
      toastError(err, 'Earlier messages could not be loaded');
    }
  }

  function takeSession(next) {
    const at = sessions.findIndex((s) => s.id === next.id);
    if (at !== -1) sessions.splice(at, 1);
    sessions.unshift(next);
    sessions.sort((a, b) => (a.updated_at < b.updated_at ? 1 : a.updated_at > b.updated_at ? -1 : b.id - a.id));
    if (session?.id === next.id) {
      session = next;
      renderSession();
    }
    history?.refresh();
  }

  function sessionGone(sid) {
    sessions = sessions.filter((s) => s.id !== sid);
    drafts.delete(sid);
    history?.refresh();
    if (session?.id !== sid) return;
    loadTurn += 1; // an answer that is still on its way is about a session that is gone
    session = null;
    thread = createThread();
    input.value = '';
    renderThread();
    renderSession();
    files.showSession();
    if (sessions.length) openSession(sessions[0].id);
  }

  const keepDraft = () => {
    if (!session) return;
    if (input.value.trim()) drafts.set(session.id, input.value);
    else drafts.delete(session.id);
  };

  // --- what the user does ----------------------------------------------------------------------------------
  const newSession = single(async () => {
    try {
      await loadOverview(); // models may have changed since the tab was opened
    } catch (err) {
      toastError(err);
      return;
    }
    const made = await newSessionDialog({ programId: id, overview, openSettings, last: session });
    if (!made || destroyed) return;
    takeSession(made);
    showHalf('talk');
    await openSession(made.id);
    input.focus();
  });

  const pickModel = single(async (reason = '') => {
    const about = session;
    try {
      await loadOverview();
    } catch (err) {
      toastError(err);
      return false;
    }
    const changed = await modelDialog({ programId: id, overview, session: about, openSettings, reason });
    if (!changed || destroyed) return false;
    takeSession(changed);
    return true;
  });

  async function setMode(mode) {
    if (!session || session.mode === mode) return;
    const sid = session.id;
    const before = session.mode;
    session = { ...session, mode };
    try {
      takeSession((await api.put(one(sid), { mode })).session);
    } catch (err) {
      toastError(err, 'The mode could not be changed');
      if (destroyed || session?.id !== sid) return;
      session = { ...session, mode: before }; // what the server still has, also when it cannot be asked now
      renderSession();
      openSession(sid, { quiet: true });
    }
    renderEmpty();
  }

  const openRules = single(async () => {
    try {
      await loadOverview(); // "Always allow" adds rules as well
    } catch (err) {
      toastError(err);
      return;
    }
    await rulesDialog({ programId: id, rules: overview.rules, askMode: getProgram(id)?.approval_mode === 'ask' });
  });

  function openHistory() {
    history = historyDialog({
      programId: id,
      getSessions: () => sessions,
      currentId: () => session?.id,
      onOpen: (sid) => openSession(sid),
      onClose: () => {
        history = null;
      },
    });
  }

  async function send() {
    const text = input.value.trim();
    if (!text || !session || sendBtn.disabled) return;
    const sid = session.id;
    try {
      await busy(sendBtn, () => api.post(`${one(sid)}/messages`, { text }));
      drafts.delete(sid);
      if (session?.id === sid) {
        if (input.value.trim() === text) input.value = '';
        grow();
        toBottom(true);
      }
    } catch (err) {
      if (MODEL_CODES.has(err.data?.code) && session?.id === sid) {
        // The text stays in the box. With another model it is sent at once.
        if (await pickModel(errorText(err))) await send();
      } else if (err.data?.code === 'heavy_off') {
        setHeavy(false);
      } else {
        toastError(err, 'Not sent');
      }
    }
  }

  /** The switch in the program's settings was used, here or in another window. */
  function setHeavy(on) {
    if (!overview) return;
    overview.heavy_coding = on;
    renderSession();
    renderEmpty();
  }

  async function stop() {
    try {
      await busy(stopBtn, () => api.post(`${one(session.id)}/stop`));
    } catch (err) {
      toastError(err, 'Stopping failed');
    }
  }

  function grow() {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight + 2, 220)}px`;
  }
  input.addEventListener('input', grow);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      send();
    }
  });
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    send();
  });

  // --- events -------------------------------------------------------------------------------------------------
  const mine = (data) => data.program_id === id && session;

  subs.on('code.session', (data) => {
    if (data.program_id === id && overview) takeSession(data.session);
  });
  subs.on('code.session_deleted', (data) => {
    if (data.program_id === id) sessionGone(data.session_id);
  });
  subs.on('code.message', (data) => {
    if (!mine(data) || data.message.session_id !== session.id) return;
    thread.message(data.message);
    const message = thread.get(data.message.id);
    if (!message) return;
    putMessage(message);
    renderEmpty();
    grew();
  });
  subs.on('code.delta', (data) => {
    if (!mine(data) || data.session_id !== session.id) return;
    if (!thread.delta(data)) {
      if (!healTimer) healTimer = setTimeout(() => {
        healTimer = 0;
        if (!destroyed && session) openSession(session.id, { quiet: true });
      }, HEAL_MS);
      return;
    }
    dirty.add(data.message_id);
    if (!frame) frame = requestAnimationFrame(() => {
      frame = 0;
      for (const mid of dirty) {
        const message = thread.get(mid);
        if (message && !growCodeMessage(elements.get(mid), message)) putMessage(message);
      }
      dirty.clear();
      grew();
    });
  });
  subs.on('code.changes', (data) => {
    if (!mine(data) || data.session_id !== session.id) return;
    const sid = session.id;
    const turn = (changesTurn += 1);
    api.get(withQuery(one(sid), { before: 1 })).then((res) => {
      if (destroyed || session?.id !== sid || turn !== changesTurn) return;
      files.setChanges(res.changes);
      files.refreshSoon();
    }, () => {});
  });
  subs.on('code.settings', (data) => {
    if (data.program_id === id) setHeavy(data.heavy_coding);
  });
  subs.on('approvals', () => {
    // The card's text comes from the approval, which may arrive after the message.
    for (const message of thread.list.slice(-20)) if (message.tool?.status === 'awaiting_approval') putMessage(message);
  });
  subs.on('resync', () => {
    loadOverview().then(() => {
      if (!destroyed && session) openSession(session.id, { quiet: true });
    }, () => {});
  });

  const beforeUnload = (e) => {
    if (!files.dirty) return;
    e.preventDefault();
    e.returnValue = '';
  };
  window.addEventListener('beforeunload', beforeUnload);

  showHalf('talk');
  renderSession();
  begin();

  return {
    canLeave: () => files.canLeave(),
    destroy() {
      keepDraft();
      destroyed = true;
      subs.dispose();
      window.removeEventListener('beforeunload', beforeUnload);
      watcher.disconnect();
      clearTimeout(healTimer);
      if (frame) cancelAnimationFrame(frame);
      history?.close();
      files.destroy();
      root.remove();
    },
  };
}
