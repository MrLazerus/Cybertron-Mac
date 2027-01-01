// Computer pane: the live desktop of the selected program (SPEC §5 "Desktop").
//
// noVNC is loaded with a dynamic import() from /novnc/core/rfb.js (Ubuntu's novnc package).
// If that fails the pane still works: it shows a 3 s snapshot instead, with a notice.
//
// Control model: the canvas is view-only until the user presses TAKE CONTROL
// (POST /control {"holder":"user"}); HAND BACK returns it. Switching program, closing the
// pane (also when it auto-closes at the narrow breakpoint), logging out and leaving the page
// hand back automatically. These are best effort from the browser: a crash, a lost network or
// an expired session cannot be covered here, only by the server.

import { api, errorText, ticketUrl, imageUrl } from './api.js';
import { add, h, button, icon, clear, replace, storage, setBlobImage } from './dom.js';
import { getProgram, programList, on, emit } from './store.js';
import { openModal, confirmDialog, toast, toastError } from './modal.js';
import { ACCEPT, filesOf, pastedImages } from './attachments.js';
import {
  contentOf, contentOfItems, isDesktopCopy, isMac, isPasteShortcut, pasteMessage, pressPaste, sendToClipboard,
} from './desktop-paste.js';

const NOVNC_URL = '/novnc/core/rfb.js';
const KEY_WIDTH = 'cybertron.pane.width';
const KEY_OPEN = 'cybertron.pane.open';
const MIN_WIDTH = 380; // below this the pane header cannot hold its controls (see app.css @container pane)
const MIN_CENTRE = 400;
const SIDEBAR = 260;
const NARROW = '(max-width: 1100px)';
const RETRY_MIN = 1000;
const RETRY_MAX = 15000;
const THUMB_MS = 3000;
const PASTE_EVENT_MS = 300; // the browser's paste event follows its shortcut at once, or not at all

/**
 * Hand the desktop back to every program the user currently controls and wait for the server
 * to confirm (never rejects). Call it while the session is still valid, e.g. before logout:
 * the pagehide hand-back fires after the cookie is gone and is refused.
 */
export function handBackAll() {
  const held = programList().filter((program) => program.control === 'user');
  return Promise.allSettled(held.map((program) => api.post(`/api/programs/${program.id}/control`, { holder: 'program' }, { quiet401: true })));
}

let rfbModule = null;
/** Resolves to the RFB class, or null when noVNC is not available. Cached; retryable. */
function loadRfb() {
  if (!rfbModule) {
    rfbModule = import(NOVNC_URL)
      .then((mod) => (typeof mod.default === 'function' ? mod.default : null))
      .catch((err) => {
        console.warn('noVNC unavailable', err);
        return null;
      });
  }
  return rfbModule;
}

export function initComputerPane(pane, app) {
  const narrow = window.matchMedia(NARROW);
  let programId = null;
  let open = narrow.matches ? false : storage.get(KEY_OPEN, true) !== false;
  let full = false;
  let width = Number(storage.get(KEY_WIDTH, 0)) || 0;

  let rfb = null;
  let generation = 0; // bumps on every connect/disconnect so stale callbacks are ignored
  let link = 'idle'; // idle | loading | connecting | live | retry | snapshot
  let retryTimer = 0;
  let retryDelay = RETRY_MIN;
  let thumbTimer = 0;
  let thumbFails = 0;
  let controlBusy = false;

  // --- structure ---
  const handle = h('div', {
    class: 'pane-handle', role: 'separator', tabIndex: 0, 'aria-orientation': 'vertical',
    'aria-label': 'Resize computer pane', title: 'Drag to resize · double-click to reset',
  });
  const title = h('h2', { class: 'pane-title', text: 'Computer' });
  const live = h('span', { class: 'live-chip is-off' }, h('span', { class: 'dot' }), h('span', { class: 'live-text', text: 'Offline' }));
  const controlBtn = button('Take control', { icon: 'hand', cls: 'warn' });
  const pasteBtn = button('Paste', { icon: 'clipboard', iconOnly: true, cls: 'ghost' });
  const fullBtn = button('Fullscreen', { icon: 'expand', iconOnly: true, cls: 'ghost' });
  const restartBtn = button('Restart desktop', { icon: 'restart', iconOnly: true, cls: 'ghost' });
  const closeBtn = button('Close computer pane', { icon: 'close', iconOnly: true, cls: 'ghost' });
  const banner = h('div', { class: 'control-banner', hidden: true, role: 'status' },
    icon('hand'), h('span', { text: 'You have control' }),
    h('span', { class: 'banner-sub', text: 'The program cannot use the screen until you hand back.' }));
  // Shown while the paste shortcut pastes the desktop's own clipboard, not the user's.
  const pasteHint = h('span', {
    class: 'paste-hint', hidden: true, text: 'Ctrl+V: desktop\'s clipboard',
    title: 'You copied in the desktop, or sent something to its clipboard. To paste from your computer again, click outside the browser window and come back, or use the Paste button, then Ctrl+V in the desktop.',
  });
  add(banner, pasteHint);
  // The latest copy wins: after a copy made inside the desktop, or content placed there with the
  // Paste button, the shortcut pastes that. Copying elsewhere means leaving the window first.
  // Not on a Mac, where Cmd+V is the user's clipboard and Ctrl+V the desktop's.
  const mac = isMac();
  let desktopNewer = false;
  let timesAway = 0; // how often the user left the window or copied elsewhere on the page
  function setDesktopNewer(value) {
    desktopNewer = value && !mac;
    pasteHint.hidden = !desktopNewer;
  }
  const screen = h('div', { class: 'screen', 'aria-label': 'Live desktop' });
  const thumb = h('img', { class: 'screen-thumb', alt: 'Desktop snapshot', hidden: true });
  const overlay = h('div', { class: 'screen-state' });
  const notice = h('div', { class: 'screen-notice', hidden: true });
  const foot = h('footer', { class: 'pane-foot' });
  const backdrop = h('div', { class: 'pane-backdrop', hidden: true });

  replace(pane,
    handle,
    h('header', { class: 'pane-head' },
      h('div', { class: 'pane-heading' }, title, live),
      h('div', { class: 'pane-actions' }, controlBtn, pasteBtn, fullBtn, restartBtn, closeBtn)),
    banner,
    h('div', { class: 'screen-frame' }, screen, thumb, overlay),
    notice,
    foot);
  add(app, backdrop);

  // --- layout: open/closed, width, fullscreen ---
  function clampWidth(value) {
    const max = Math.max(MIN_WIDTH, window.innerWidth - SIDEBAR - MIN_CENTRE);
    return Math.round(Math.min(max, Math.max(MIN_WIDTH, value)));
  }
  const defaultWidth = () => clampWidth(Math.min(820, window.innerWidth * 0.44));

  function applyLayout() {
    const visible = open && programId != null;
    app.classList.toggle('pane-closed', !visible);
    pane.hidden = !visible;
    backdrop.hidden = !(visible && narrow.matches && !full);
    document.body.classList.toggle('desktop-full', visible && full);
    const w = clampWidth(width || defaultWidth());
    app.style.setProperty('--pane-w', `${w}px`);
    handle.setAttribute('aria-valuenow', String(w));
    replace(fullBtn, icon(full ? 'shrink' : 'expand'));
    fullBtn.title = full ? 'Exit fullscreen' : 'Fullscreen';
    fullBtn.setAttribute('aria-label', fullBtn.title);
    emit('pane', { open: visible });
    // noVNC rescales on container resize; nudge it for browsers without ResizeObserver hooks.
    window.requestAnimationFrame(() => window.dispatchEvent(new Event('resize')));
  }

  function setOpen(value, { persist = true } = {}) {
    if (open === value) return;
    open = value;
    if (!open) {
      full = false;
      releaseControl(programId);
    }
    if (persist && !narrow.matches) storage.set(KEY_OPEN, open);
    applyLayout();
    sync();
  }

  function setFull(value) {
    full = value;
    applyLayout();
    if (rfb && !rfb.viewOnly) rfb.focus();
  }

  // Drag to resize (pointer capture keeps the drag alive over the canvas).
  let dragging = false;
  handle.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    dragging = true;
    handle.setPointerCapture(e.pointerId);
    document.body.classList.add('is-resizing');
    e.preventDefault();
  });
  handle.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    width = clampWidth(window.innerWidth - e.clientX);
    app.style.setProperty('--pane-w', `${width}px`);
  });
  const endDrag = (e) => {
    if (!dragging) return;
    dragging = false;
    try {
      handle.releasePointerCapture(e.pointerId);
    } catch {
      /* capture already gone */
    }
    document.body.classList.remove('is-resizing');
    storage.set(KEY_WIDTH, width);
    applyLayout();
  };
  handle.addEventListener('pointerup', endDrag);
  handle.addEventListener('pointercancel', endDrag);
  handle.addEventListener('dblclick', () => {
    width = 0;
    storage.set(KEY_WIDTH, 0);
    applyLayout();
  });
  handle.addEventListener('keydown', (e) => {
    const step = e.shiftKey ? 96 : 24;
    const current = clampWidth(width || defaultWidth());
    if (e.key === 'ArrowLeft') width = clampWidth(current + step);
    else if (e.key === 'ArrowRight') width = clampWidth(current - step);
    else if (e.key === 'Home') width = clampWidth(99999);
    else if (e.key === 'End') width = MIN_WIDTH;
    else return;
    e.preventDefault();
    storage.set(KEY_WIDTH, width);
    applyLayout();
  });
  window.addEventListener('resize', (e) => {
    if (e.isTrusted) app.style.setProperty('--pane-w', `${clampWidth(width || defaultWidth())}px`);
  });
  narrow.addEventListener('change', () => {
    if (narrow.matches && open && !full) {
      // Becomes an overlay and starts closed. The pane (and its Hand back button) disappears,
      // so control must go back to the program exactly as when the user closes the pane.
      releaseControl(programId);
      open = false;
    }
    applyLayout();
    sync();
  });
  backdrop.addEventListener('click', () => setOpen(false));

  // --- connection ---
  function setLive(kind, text) {
    live.className = `live-chip is-${kind}`;
    live.querySelector('.live-text').textContent = text;
  }

  function showOverlay(kind, { heading = '', text = '', actions = [] } = {}) {
    clear(overlay);
    overlay.hidden = !kind;
    overlay.className = `screen-state ${kind ? `is-${kind}` : ''}`;
    if (!kind) return;
    if (kind === 'busy') add(overlay, h('div', { class: 'spinner' }));
    else add(overlay, icon(kind === 'error' ? 'warn' : 'monitor', 'big'));
    add(overlay, h('h3', { text: heading }));
    if (text) add(overlay, h('p', { class: 'muted', text }));
    if (actions.length) add(overlay, h('div', { class: 'state-actions' }, actions));
  }

  function showNotice(text, action = null) {
    notice.hidden = !text;
    replace(notice, text ? icon('warn') : null, text ? h('span', { text }) : null, action);
  }

  function dropRfb() {
    generation += 1;
    window.clearTimeout(retryTimer);
    if (rfb) {
      const old = rfb;
      rfb = null;
      try {
        old.disconnect();
      } catch {
        /* already closed */
      }
    }
    clear(screen);
    pane.classList.remove('has-control');
    banner.hidden = true;
  }

  function stopThumbs() {
    window.clearInterval(thumbTimer);
    thumbTimer = 0;
    thumb.hidden = true;
    setBlobImage(thumb, null);
  }

  function refreshThumb() {
    if (programId == null || document.hidden) return;
    const id = programId;
    // Fetched (with the session key) and shown as a blob: URL; a plain <img src> could not
    // send the key. The frame is complete before it is swapped in, so the picture never flashes.
    imageUrl(`/api/programs/${id}/screenshot?t=${Date.now()}`).then((src) => {
      if (programId !== id || link !== 'snapshot') {
        URL.revokeObjectURL(src);
        return;
      }
      thumbFails = 0;
      setBlobImage(thumb, src);
      thumb.hidden = false;
      showOverlay('');
    }, () => {
      if (programId !== id || link !== 'snapshot') return;
      thumbFails += 1;
      if (thumbFails >= 2) {
        thumb.hidden = true;
        showOverlay('idle', { heading: 'No picture', text: 'The desktop did not return a snapshot. It may still be starting.' });
      }
    });
  }

  function startSnapshots() {
    link = 'snapshot';
    setLive('snapshot', 'Snapshots');
    showNotice('Live view unavailable: noVNC is not installed on the grid (apt install novnc). Showing a snapshot every 3 s.',
      button('Retry live view', {
        cls: 'ghost small',
        onClick: () => {
          rfbModule = null;
          stopThumbs();
          link = 'idle';
          showNotice('');
          sync();
        },
      }));
    showOverlay('busy', { heading: 'Loading snapshot' });
    thumbFails = 0;
    refreshThumb();
    window.clearInterval(thumbTimer);
    thumbTimer = window.setInterval(refreshThumb, THUMB_MS);
  }

  function scheduleRetry(reason) {
    if (rfb) return;
    link = 'retry';
    applyControl();
    const delay = retryDelay;
    retryDelay = Math.min(RETRY_MAX, retryDelay * 2);
    setLive('off', 'Reconnecting');
    const gen = generation;
    showOverlay('busy', {
      heading: 'Signal lost',
      text: `${reason} Reconnecting in ${Math.round(delay / 1000)} s…`,
      actions: [button('Reconnect now', {
        icon: 'restart',
        onClick: () => {
          if (gen !== generation) return;
          window.clearTimeout(retryTimer);
          connect();
        },
      })],
    });
    window.clearTimeout(retryTimer);
    retryTimer = window.setTimeout(() => {
      if (gen === generation) connect();
    }, delay);
  }

  async function connect() {
    const id = programId;
    if (id == null) return;
    dropRfb();
    const gen = generation;
    link = 'loading';
    applyControl();
    setLive('wait', 'Connecting');
    showOverlay('busy', { heading: 'Connecting to desktop' });
    const RFB = await loadRfb();
    if (gen !== generation || programId !== id) return;
    if (!RFB) {
      startSnapshots();
      return;
    }
    link = 'connecting';
    const scheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
    // A WebSocket cannot send the session-key header: it gets a one-time ticket, a fresh one
    // for every (re)connect.
    let ticketed;
    try {
      ticketed = await ticketUrl(`/api/programs/${id}/vnc`);
    } catch (err) {
      if (gen !== generation || programId !== id) return;
      if (err && err.status === 401) return; // on the way to the login page
      scheduleRetry('The grid did not authorize the live view.');
      return;
    }
    if (gen !== generation || programId !== id) return;
    const url = `${scheme}://${window.location.host}${ticketed}`;
    let client;
    try {
      client = new RFB(screen, url, { shared: true });
    } catch (err) {
      console.error('RFB failed to start', err);
      scheduleRetry('The viewer could not start.');
      return;
    }
    rfb = client;
    client.scaleViewport = true;
    client.resizeSession = false;
    client.viewOnly = getProgram(id)?.control !== 'user';
    try {
      client.background = '#02060a';
      client.focusOnClick = true;
    } catch {
      /* optional properties */
    }
    client.addEventListener('connect', () => {
      if (gen !== generation) return;
      link = 'live';
      retryDelay = RETRY_MIN;
      showOverlay('');
      applyControl();
    });
    client.addEventListener('disconnect', (e) => {
      if (gen !== generation) return;
      rfb = null;
      clear(screen);
      const program = getProgram(id);
      if (open && program && program.desktop === 'running') {
        scheduleRetry(e.detail && e.detail.clean ? 'The desktop closed the connection.' : 'The connection dropped.');
      } else {
        link = 'idle';
        sync();
      }
    });
    client.addEventListener('securityfailure', (e) => {
      if (gen !== generation) return;
      console.warn('VNC security failure', e.detail);
    });
    client.addEventListener('credentialsrequired', () => {
      if (gen !== generation) return;
      // The grid's VNC sockets use SecurityTypes None; a password prompt means misconfiguration.
      dropRfb();
      link = 'idle';
      setLive('off', 'Refused');
      showOverlay('error', {
        heading: 'Desktop asked for a password',
        text: 'Cybertron desktops run without VNC authentication on a private socket. Restart the desktop to restore its configuration.',
        actions: [button('Restart desktop', { icon: 'restart', onClick: () => desktopAction('restart', restartBtn) })],
      });
    });
  }

  async function desktopAction(action, btn) {
    const id = programId;
    if (id == null) return;
    btn.disabled = true;
    try {
      await api.post(`/api/programs/${id}/desktop`, { action });
    } catch (err) {
      toastError(err, `Desktop ${action} failed`);
    } finally {
      btn.disabled = false;
    }
  }

  /** Reflect who holds control on the viewer and the chrome around it. */
  function applyControl() {
    const program = programId == null ? null : getProgram(programId);
    const mine = Boolean(program && program.control === 'user');
    const liveNow = link === 'live' && rfb;
    if (rfb) rfb.viewOnly = !mine;
    pane.classList.toggle('has-control', mine);
    banner.hidden = !mine;
    if (!mine) setDesktopNewer(false); // the program may copy something else meanwhile
    const controlLabel = mine ? 'Hand back' : 'Take control';
    replace(controlBtn, icon(mine ? 'monitor' : 'hand'), h('span', { class: 'btn-label', text: controlLabel }));
    // The label is hidden in a narrow pane (icon only): keep the name for assistive tech.
    controlBtn.setAttribute('aria-label', controlLabel);
    controlBtn.classList.toggle('primary', mine);
    controlBtn.classList.toggle('warn', !mine);
    controlBtn.disabled = controlBusy || (!mine && !liveNow);
    controlBtn.title = mine
      ? 'Return the desktop to the program'
      : liveNow ? 'Use the mouse and keyboard on this desktop' : 'Available when the live view is connected';
    // A viewer who only watches must not write the program's clipboard (the server refuses too).
    pasteBtn.disabled = !(liveNow && mine);
    pasteBtn.title = liveNow && !mine ? 'Take control first to paste into the desktop' : 'Paste your clipboard (text or image) into the desktop';
    if (liveNow) setLive(mine ? 'control' : 'live', mine ? 'You control' : 'Live');
  }

  async function setControl(holder) {
    const id = programId;
    if (id == null || controlBusy) return;
    controlBusy = true;
    applyControl();
    try {
      await api.post(`/api/programs/${id}/control`, { holder });
      if (holder === 'user' && rfb && programId === id) {
        rfb.viewOnly = false;
        rfb.focus();
      }
    } catch (err) {
      toastError(err, holder === 'user' ? 'Could not take control' : 'Could not hand back');
    } finally {
      controlBusy = false;
      applyControl();
    }
  }

  /** Fire-and-forget hand back for a program we are leaving. */
  function releaseControl(id, keepalive = false) {
    const program = id == null ? null : getProgram(id);
    if (!program || program.control !== 'user') return;
    api.post(`/api/programs/${id}/control`, { holder: 'program' }, { keepalive, quiet401: true }).catch(() => {});
  }

  /** Bring the pane in line with the program's desktop state. */
  function sync() {
    const program = programId == null ? null : getProgram(programId);
    if (!program || !open) {
      dropRfb();
      stopThumbs();
      link = 'idle';
      return;
    }
    title.textContent = `${program.name}'s computer`;
    replace(foot,
      h('span', { text: program.display != null ? `Display :${program.display}` : 'No display' }),
      h('span', { text: `user program-${program.slug}` }),
      h('span', { class: 'foot-detail', text: program.status_detail || '' }));
    restartBtn.disabled = program.desktop === 'starting';

    if (program.desktop === 'running') {
      if (link === 'idle') {
        retryDelay = RETRY_MIN;
        connect();
      } else {
        applyControl();
      }
      return;
    }
    // Not running: no viewer, explain why and offer the way out.
    dropRfb();
    stopThumbs();
    showNotice('');
    link = 'idle';
    setDesktopNewer(false); // its clipboard is gone with it; control may survive a restart
    applyControl();
    if (program.desktop === 'starting') {
      setLive('wait', 'Booting');
      showOverlay('busy', { heading: 'Desktop is booting', text: 'XFCE, the browser and the terminal are starting. This takes a few seconds.' });
    } else if (program.desktop === 'failed') {
      setLive('off', 'Failed');
      showOverlay('error', {
        heading: 'Desktop failed to start',
        text: program.status_detail || 'The desktop service reported a failure.',
        actions: [button('Restart desktop', { icon: 'restart', cls: 'primary', onClick: (e) => desktopAction('restart', e.currentTarget) })],
      });
    } else {
      setLive('off', 'Stopped');
      showOverlay('idle', {
        heading: 'Desktop is stopped',
        text: `${program.name}'s computer is powered down.`,
        actions: [button('Start desktop', { icon: 'power', cls: 'primary', onClick: (e) => desktopAction('start', e.currentTarget) })],
      });
    }
  }

  // --- actions ---
  controlBtn.addEventListener('click', () => {
    const program = programId == null ? null : getProgram(programId);
    if (!program) return;
    setControl(program.control === 'user' ? 'program' : 'user');
  });

  const canPaste = () => Boolean(rfb && !rfb.viewOnly && link === 'live' && getProgram(programId)?.control === 'user');

  // --- paste (SPEC §5 "Desktop") ---
  // The paste shortcut is held back from the desktop, which would paste its old clipboard: the
  // browser's paste event brings the content, it goes to the desktop's clipboard, and only then
  // is Ctrl+V pressed there.
  let pasteTimer = 0; // running: a shortcut was held back and its paste event is due
  let pasting = false;
  let ctrlHeld = false;

  function disarmPaste() {
    window.clearTimeout(pasteTimer);
    pasteTimer = 0;
  }

  /** Send `content`; with `press` also press Ctrl+V there. Resolves to whether it was sent. */
  async function deliver(content, { press = false } = {}) {
    if (pasting) return false;
    if (!canPaste()) {
      toast('Take control of the desktop first, then paste again.', { kind: 'error' });
      return false;
    }
    const id = programId;
    const gen = generation;
    const away = timesAway;
    pasting = true;
    try {
      const reply = await sendToClipboard(id, content);
      // The user may have moved on during the upload: never type into something else.
      const here = programId === id && gen === generation && canPaste();
      const pressed = press && here && screen.contains(document.activeElement);
      if (pressed) pressPaste(rfb, { mac, ctrlHeld });
      else if (here && away === timesAway) setDesktopNewer(true); // else there may be a newer copy
      toast(pasteMessage(getProgram(id)?.name || 'the program', content, reply, pressed), { kind: 'ok' });
      return true;
    } catch (err) {
      toast(`Not pasted: ${errorText(err)}`, { kind: 'error' });
      return false;
    } finally {
      pasting = false;
    }
  }

  /** Read the clipboard directly (secure origins, with permission); otherwise ask in a dialog. */
  async function pasteFromClipboard(options) {
    let content = null;
    try {
      content = await contentOfItems(await navigator.clipboard.read());
    } catch {
      /* not available on plain http, or not permitted */
    }
    if (content) {
      if (await deliver(content, options) && !options?.press && canPaste()) rfb.focus();
    } else if (canPaste()) {
      openPasteDialog();
    }
  }

  function openPasteDialog() {
    const id = programId;
    let image = null;
    const area = h('textarea', { class: 'paste-area', rows: 6, placeholder: 'Paste text or an image here…', 'aria-label': 'Clipboard text or image' });
    const picker = h('input', { type: 'file', accept: ACCEPT, hidden: true });
    const picked = h('p', { text: 'Drop an image here' });
    const choose = (files) => {
      if (!files.length) return;
      [image] = files;
      picked.textContent = `Image: ${image.name || 'from the clipboard'}`;
      area.disabled = true;
      clearBtn.hidden = false;
    };
    const clearBtn = button('Remove image', { cls: 'small ghost', onClick: () => {
      image = null;
      picked.textContent = 'Drop an image here';
      area.disabled = false;
      clearBtn.hidden = true;
    } });
    clearBtn.hidden = true;
    const drop = h('div', { class: 'dropzone' }, icon('upload'), picked,
      h('div', { class: 'drop-actions' }, button('Choose image', { cls: 'small', onClick: () => picker.click() }), clearBtn), picker);
    const form = h('div', { class: 'paste-form' },
      h('p', { class: 'modal-text', text: 'Places text or an image on the desktop\'s clipboard. Then press Ctrl+V on the desktop.' }),
      area, drop);
    picker.addEventListener('change', () => {
      choose(Array.from(picker.files || []));
      picker.value = '';
    });
    area.addEventListener('paste', (e) => {
      const files = pastedImages(e.clipboardData);
      if (!files.length) return; // text: the browser inserts it
      e.preventDefault();
      choose(files);
    });
    const carriesFiles = (e) => Array.from(e.dataTransfer?.types || []).includes('Files');
    form.addEventListener('dragover', (e) => {
      if (!carriesFiles(e)) return;
      e.preventDefault();
      drop.classList.add('is-drag');
    });
    form.addEventListener('dragleave', () => drop.classList.remove('is-drag'));
    form.addEventListener('drop', (e) => {
      if (!carriesFiles(e)) return;
      e.preventDefault();
      drop.classList.remove('is-drag');
      choose(filesOf(e.dataTransfer));
    });
    const sendBtn = button('Send to desktop', { icon: 'clipboard', cls: 'primary' });
    const modal = openModal({ title: 'Paste into the desktop', cls: 'modal-sm', body: [form], actions: [sendBtn] });
    sendBtn.addEventListener('click', async () => {
      // Control can be lost while this dialog is open. It stays open then, so nothing is lost.
      if (programId !== id || !canPaste()) {
        toast('Take control of the desktop first, then send again.', { kind: 'error' });
        return;
      }
      sendBtn.disabled = true;
      const sent = await deliver(image ? { image } : { text: area.value });
      sendBtn.disabled = false;
      if (!sent) return;
      modal.close();
      if (canPaste()) rfb.focus();
    });
    area.focus();
  }

  pasteBtn.addEventListener('click', () => {
    if (canPaste()) pasteFromClipboard();
  });

  // Capture phase on the element around noVNC's canvas: runs before noVNC sees the key.
  screen.addEventListener('keydown', (e) => {
    if (e.code === 'ControlLeft') ctrlHeld = true;
    if (!canPaste()) return;
    if (isDesktopCopy(e)) setDesktopNewer(true);
    if (!isPasteShortcut(e, mac) || desktopNewer) return;
    e.stopImmediatePropagation();
    if (e.repeat || pasting || pasteTimer) {
      e.preventDefault();
      return;
    }
    // Not prevented: the paste event is the browser's default action for this key. Should a
    // browser not fire one over a canvas, read the clipboard the way the button does.
    pasteTimer = window.setTimeout(() => {
      pasteTimer = 0;
      if (canPaste()) pasteFromClipboard({ press: true });
    }, PASTE_EVENT_MS);
  }, true);
  screen.addEventListener('keyup', (e) => {
    if (e.code === 'ControlLeft') ctrlHeld = false;
  }, true);
  document.addEventListener('paste', (e) => {
    if (!pasteTimer) return; // not ours: the chat box, a dialog
    disarmPaste();
    if (!screen.contains(document.activeElement)) return; // the focus moved on: this paste goes there
    e.preventDefault();
    e.stopImmediatePropagation();
    const content = contentOf(e.clipboardData);
    if (content) deliver(content, { press: true });
    else toast('Your clipboard has no text or image to paste.', { kind: 'error' });
  }, true);
  const copiedElsewhere = () => {
    timesAway += 1;
    setDesktopNewer(false);
  };
  document.addEventListener('copy', copiedElsewhere);
  document.addEventListener('cut', copiedElsewhere);
  window.addEventListener('blur', () => {
    ctrlHeld = false;
    copiedElsewhere();
  });

  fullBtn.addEventListener('click', () => setFull(!full));
  closeBtn.addEventListener('click', () => {
    if (full) setFull(false);
    else setOpen(false);
  });
  restartBtn.addEventListener('click', async () => {
    const program = programId == null ? null : getProgram(programId);
    if (!program) return;
    const yes = await confirmDialog({
      title: 'Restart desktop',
      message: `Restart ${program.name}'s desktop?`,
      detail: 'Open windows, the browser session and running shell commands on that desktop are closed.',
      confirmLabel: 'Restart',
      danger: true,
    });
    if (yes) desktopAction('restart', restartBtn);
  });
  document.addEventListener('keydown', (e) => {
    // Esc leaves fullscreen only while viewing; in control it belongs to the desktop.
    if (e.key !== 'Escape' || !full || document.querySelector('dialog[open]')) return;
    const program = programId == null ? null : getProgram(programId);
    if (program && program.control === 'user') return;
    setFull(false);
  });
  window.addEventListener('pagehide', () => releaseControl(programId, true));
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && link === 'snapshot') refreshThumb();
  });

  on('program', (program) => {
    if (program.id === programId) sync();
  });
  on('program.deleted', (id) => {
    if (id === programId) api2.setProgram(null);
  });

  const api2 = {
    setProgram(id) {
      const next = id == null ? null : Number(id);
      if (next === programId) return;
      releaseControl(programId);
      dropRfb();
      stopThumbs();
      showNotice('');
      link = 'idle';
      disarmPaste();
      setDesktopNewer(false);
      programId = next;
      if (programId == null) full = false;
      applyLayout();
      sync();
    },
    toggle() {
      setOpen(!open);
    },
    open() {
      setOpen(true);
    },
    isOpen: () => open && programId != null,
  };

  applyLayout();
  return api2;
}
