// Chat tab: message timeline + composer (SPEC §5 "Chat").
//
// Timeline rules:
//  - history pages load upward when the user nears the top; scroll position is preserved;
//  - streaming deltas patch the existing element (markdown re-rendered at most once a frame);
//  - message.updated replaces the element but keeps <details> open state;
//  - the view only follows new output while the user is at the bottom ("stick"); otherwise a
//    NEW ACTIVITY button appears instead of yanking the scroll position.

import { api, errorText, imageUrl } from '../api.js';
import {
  ACCEPT, MAX_ATTACHMENTS, NO_VISION_WARNING, createShotCache, filesOf, fitToRoom, humanSize, messageForm,
  modelSeesImages, pastedImages, shotKey, unsentText, vetFiles,
} from '../attachments.js';
import { add, h, button, icon, clear, replace, clockTime, fullTime, busy } from '../dom.js';
import { avatar } from '../avatars.js';
import { state, getProgram, scope, on } from '../store.js';
import { timeline, loadLatest, loadOlder, dropTimeline, addLocal } from '../messages.js';
import { setMarkdown } from '../markdown.js';
import { act, openModal, confirmDialog, toast, toastError } from '../modal.js';
import { approvalActions, cardDetails, gpuApproval, originNote } from '../approvals.js';
import { isGpuTool } from '../gpu-texts.js';
import { holdText, teamsHash, unitPauseText, wakeLine } from '../teams-model.js';
import { kindBadge, setText } from './teams-parts.js';
import { APPROVAL_CARD, toolIcon, toolLabel, toolSummary, toolStatusLabel, toolImageNoun, prettyArgs } from '../tools.js';
import { talkControl, insertIntoPrompt } from '../speech.js';
import { spliceText } from '../speech-model.js';

const STICK_PX = 64;
const TOP_TRIGGER_PX = 240;
const MAX_INPUT_PX = 220;
const drafts = new Map(); // programId → unsent composer text
const draftImages = new Map(); // programId → [{file, url, sending}] pictures attached but not sent yet
// programId → the composer on screen for that program. A send() that finishes after its own view was
// left settles the drafts through this, so the view that replaced it shows what is really left.
const composers = new Map();

/** Take pictures that have been sent out of a program's draft (by identity: others may have been added since). */
function dropDraftImages(programId, items) {
  const gone = new Set(items);
  for (const item of gone) URL.revokeObjectURL(item.url);
  const rest = (draftImages.get(programId) || []).filter((item) => !gone.has(item));
  if (rest.length) draftImages.set(programId, rest);
  else draftImages.delete(programId);
}

const ACTIVE = new Set(['working', 'waiting_user', 'waiting_approval']);

// Tool screenshots and the pictures attached to user messages are fetched with the session key
// (an <img src> cannot send it) and shown as blob: URLs. They load when they come near the
// viewport; a small cache keeps re-renders of the same card (every tool update rebuilds it)
// from fetching again.
// Keys come from shotKey(): row ids alone are reused by the server after a conversation reset.
const shots = createShotCache((path) => imageUrl(path, { cache: 'default' }), (src) => URL.revokeObjectURL(src));
const shotJobs = new WeakMap(); // <img> waiting to be loaded → () => void
const shotUrl = (key, path) => shots.url(key, path);

on('program.deleted', (programId) => shots.forget(programId));
on('storage', ({ programs }) => programs.forEach((programId) => shots.forget(programId)));

const shotObserver = typeof IntersectionObserver === 'function'
  ? new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      shotObserver.unobserve(entry.target);
      const run = shotJobs.get(entry.target);
      shotJobs.delete(entry.target);
      if (run) run();
    }
  }, { rootMargin: '600px 0px' })
  : null;

function lazyShot(img, messageId, path, onFail) {
  const run = () => shotUrl(messageId, path).then((src) => {
    img.src = src;
  }, onFail);
  if (shots.has(messageId) || !shotObserver) {
    run();
    return;
  }
  shotJobs.set(img, run);
  shotObserver.observe(img);
}

function openImage(src, caption) {
  const img = h('img', { class: 'lightbox-img', src, alt: caption });
  openModal({ title: caption, label: 'Image preview', cls: 'modal-wide lightbox', body: img });
}

/** One picture of a user message: a thumbnail that opens the image viewer. */
function attachedImage(message, picture, index) {
  if (picture.removed) {
    return h('p', { class: 'hint msg-image-gone' }, icon('image'), h('span', { text: `${picture.name || `Image ${index + 1}`}: removed to save space` }));
  }
  const src = `/api/programs/${message.program_id}/messages/${message.id}/images/${picture.id}`;
  const key = shotKey(message, picture);
  const label = picture.name || `Image ${index + 1}`;
  const size = picture.width && picture.height ? `${picture.width}×${picture.height} px · ` : '';
  const caption = `${label} · ${size}${humanSize(picture.size)}`;
  const img = h('img', { class: 'msg-image', alt: `Attached image: ${label}` });
  const thumb = h('button', {
    type: 'button', class: 'shot-btn msg-image-btn', title: `Enlarge ${label}`,
    onClick: () => shotUrl(key, src).then((url) => openImage(url, caption), () => {}),
  }, img);
  const failed = () => thumb.replaceWith(h('p', { class: 'hint', text: 'Image unavailable.' }));
  img.addEventListener('error', failed);
  lazyShot(img, key, src, failed);
  return thumb;
}

function whoHeader(program, message) {
  return h('header', { class: 'msg-who' },
    avatar(program, 'sm'),
    h('span', { class: 'who-name', text: program?.name || 'Program' }),
    h('time', { class: 'msg-time', text: clockTime(message.created_at), title: fullTime(message.created_at) }));
}

function thinkingBlock(message, wasOpen) {
  const text = h('div', { class: 'thinking-text', text: message.reasoning || '' });
  const live = message.streaming && !message.content;
  const details = h('details', { class: ['thinking', live ? 'is-live' : ''] },
    h('summary', null, icon('brain'), h('span', { text: live ? 'Thinking…' : 'Thinking' }),
      h('span', { class: 'muted small thinking-size', text: `${(message.reasoning || '').length} chars` })),
    text);
  details.open = wasOpen ?? false;
  return { details, text };
}

/** Build the element for one message. prev = previous element (to keep UI state on update). */
function renderMessage(message, program, prev = null) {
  const kind = message.kind || 'text';
  const wasOpen = (selector) => {
    const node = prev?.querySelector(selector);
    return node ? node.open : undefined;
  };
  const refs = {};
  let el;

  if (kind === 'notice') {
    el = h('div', { class: 'msg msg-notice', role: 'note' },
      h('span', { class: 'notice-line' }),
      h('span', { class: 'notice-text', text: message.content || '' , title: fullTime(message.created_at) }),
      h('span', { class: 'notice-line' }));
  } else if (kind === 'error') {
    el = h('article', { class: 'msg msg-error' },
      h('header', { class: 'card-head' }, icon('warn'), h('span', { class: 'label', text: 'Error' }),
        h('time', { class: 'msg-time', text: clockTime(message.created_at) })),
      h('div', { class: 'error-body', text: message.content || 'Unknown error.' }));
  } else if (kind === 'question') {
    const body = h('div', { class: 'md' });
    setMarkdown(body, message.content || '');
    el = h('article', { class: 'msg msg-program msg-question' },
      whoHeader(program, message),
      h('div', { class: 'question-card' },
        h('header', { class: 'card-head' }, icon('question'), h('span', { class: 'label', text: 'Program asks' })),
        originNote(message.origin),
        body,
        h('p', { class: 'hint', text: 'Answer in the message box below. Your reply resumes the run.' })));
  } else if (kind === 'tool_call') {
    const tool = message.tool || {};
    const status = tool.status || 'running';
    const card = h('details', { class: ['tool-card', `ts-${status}`, tool.trimmed ? 'is-trimmed' : ''] });
    card.open = wasOpen('.tool-card') ?? (status === 'awaiting_approval' && !isGpuTool(tool.name)); // a GPU card says it in words below
    add(card, h('summary', null,
      h('span', { class: 'tool-icon' }, icon(toolIcon(tool.name))),
      h('span', { class: 'tool-name', text: toolLabel(tool.name) }),
      h('span', { class: 'tool-args', text: toolSummary(tool.name, tool.args, tool.trimmed?.args) }),
      h('span', { class: 'tool-status' }, h('span', { class: 'dot' }), toolStatusLabel(status))));
    const inbox = Array.isArray(tool.team) ? tool.team : [];
    const body = h('div', { class: 'tool-body' },
      tool.trimmed ? h('p', { class: 'hint', text: 'Details removed to save space' }) : null,
      // The result below can be cut; this list comes from the server and is complete.
      inbox.length ? h('div', { class: 'label', text: 'Messages it read' }) : null,
      inbox.length ? h('ul', { class: 'inbox-list' }, inbox.map((m) => h('li', null, kindBadge(m.kind), h('span', { text: `${m.message_id} from ${m.name || 'Cybertron'}` }),
        m.chain_id == null ? null : h('a', { class: 'small', href: teamsHash({ page: 'messages', chainId: m.chain_id }), 'aria-label': `Open the chain of message ${m.message_id}`, text: 'Open chain' })))) : null,
      cardDetails(tool.name, tool.args) || [h('div', { class: 'label', text: 'Arguments' }),
        h('pre', { class: 'tool-pre', text: prettyArgs(tool.args) })]);
    if (tool.result) {
      add(body, h('div', { class: 'label', text: status === 'error' ? 'Error' : 'Result' }),
        h('pre', { class: ['tool-pre', status === 'error' ? 'is-error' : ''], text: tool.result }));
    } else if (status === 'running') {
      add(body, h('p', { class: 'hint', text: 'Running…' }));
    }
    add(card, body);
    el = h('article', { class: 'msg msg-program msg-tool' }, whoHeader(program, message), card);
    if (status === 'awaiting_approval' && tool.approval_id != null) {
      add(el, h('div', { class: 'approval-card' },
        isGpuTool(tool.name) ? gpuApproval(tool.gpu, tool.args, program?.name, wasOpen('.approval-detail'))
          : h('p', { class: 'approval-text' }, icon('shield'),
            h('span', { text: tool.name === APPROVAL_CARD
              ? `${program?.name || 'The program'} asks you to approve what the card above says. It counts once, for exactly this.`
              : tool.name === 'model_call' ? `${program?.name || 'The program'} wants to go on with this run. Allow it?`
              : `${program?.name || 'The program'} wants to run ${tool.name}. Allow it?` })),
        originNote(message.origin),
        tool.rule && tool.rule.text ? h('p', { class: 'approval-rule', text: tool.rule.text }) : null,
        approvalActions(tool.approval_id, tool.name, message.origin, tool.rule, tool.can_always)));
    }
    if (tool.has_image) {
      const src = `/api/programs/${message.program_id}/messages/${message.id}/image`;
      const caption = `${toolLabel(tool.name)} · ${clockTime(message.created_at)}`;
      const noun = toolImageNoun(tool.name);
      const img = h('img', { class: 'tool-shot', alt: `${noun} from ${tool.name}` });
      const shot = h('button', {
        type: 'button', class: 'shot-btn', title: `Enlarge ${noun.toLowerCase()}`,
        onClick: () => shotUrl(shotKey(message), src).then((url) => openImage(url, caption), () => {}),
      }, img);
      const failed = () => shot.replaceWith(h('p', { class: 'hint', text: `${noun} unavailable.` }));
      img.addEventListener('error', failed);
      lazyShot(img, shotKey(message), src, failed);
      add(el, shot);
    }
  } else if (message.role === 'user') {
    const body = h('div', { class: 'md' });
    setMarkdown(body, message.content || '');
    const source = message.source === 'routine' ? 'Routine' : message.source === 'system' ? 'System' : 'User';
    const pictures = Array.isArray(message.images) ? message.images : [];
    el = h('article', { class: ['msg', 'msg-user', message.source === 'routine' ? 'from-routine' : ''] },
      // A message may be pictures only: then there is no empty bubble.
      (message.content || '').trim() || !pictures.length ? h('div', { class: 'bubble' }, body) : null,
      pictures.length ? h('div', { class: 'msg-images' }, pictures.map((picture, index) => attachedImage(message, picture, index))) : null,
      h('div', { class: 'msg-meta' },
        message.source === 'routine' ? icon('clock') : null,
        h('span', { text: source }),
        h('time', { text: clockTime(message.created_at), title: fullTime(message.created_at) })));
  } else if (message.role === 'system') {
    el = h('div', { class: 'msg msg-notice', role: 'note' },
      h('span', { class: 'notice-line' }),
      h('span', { class: 'notice-text', text: message.content || '' }),
      h('span', { class: 'notice-line' }));
  } else {
    // assistant text (possibly streaming)
    el = h('article', { class: ['msg', 'msg-program', 'msg-text', message.streaming ? 'is-streaming' : ''] }, whoHeader(program, message));
    if ((message.reasoning || '').trim()) {
      const thinking = thinkingBlock(message, wasOpen('.thinking'));
      refs.thinking = thinking;
      add(el, thinking.details);
    }
    const hasContent = Boolean((message.content || '').trim());
    const hasReasoning = Boolean((message.reasoning || '').trim());
    // A finished message with neither text nor thinking (e.g. a step that only called tools)
    // shows nothing at all; the element stays in the timeline, hidden, so later updates and
    // ordering still find it. Thinking-only messages show just the collapsible row.
    if (!hasContent && !hasReasoning && !message.streaming) el.hidden = true;
    el.classList.toggle('is-thinking-only', hasReasoning && !hasContent);
    const body = h('div', { class: 'md', hidden: !hasContent });
    setMarkdown(body, message.content || '');
    refs.body = body;
    add(el, body);
    if (message.streaming && !hasContent && !hasReasoning) {
      add(el, h('div', { class: 'typing', 'aria-label': 'Program is responding' }, h('i'), h('i'), h('i')));
    }
  }
  el.dataset.mid = String(message.id);
  el.refs = refs;
  return el;
}

function statusLine(program) {
  if (state.kill) return { cls: 'sl-error', text: 'GRID HALTED — the kill switch is on. Release it to run programs.' };
  if (!program) return null;
  const detail = program.status_detail ? ` · ${program.status_detail}` : '';
  switch (program.status) {
    case 'working':
      return { cls: 'sl-working', text: `${program.name} is working${detail}`, tracer: true };
    case 'waiting_user':
      return program.control === 'user'
        ? { cls: 'sl-waiting', text: 'You have control of the desktop. Hand back when you are done.' }
        : { cls: 'sl-waiting', text: `${program.name} is waiting for you${detail}` };
    case 'waiting_approval':
      return { cls: 'sl-waiting', text: `${program.name} needs your approval${detail}` };
    case 'paused':
      return { cls: 'sl-muted', text: unitPauseText(program) ? `${program.name} is paused with its unit.` : `${program.name} is paused. Resume to let it continue.` };
    case 'error':
      return { cls: 'sl-error', text: `Error${detail || ' · see the last message'}` };
    case 'starting':
      return { cls: 'sl-muted', text: 'Desktop is booting. You can already send a message.' };
    case 'offline':
      return { cls: 'sl-muted', text: 'Desktop is offline. Start it from the computer pane.' };
    default:
      return program.control === 'user'
        ? { cls: 'sl-waiting', text: 'You have control of the desktop. Screen tools are on hold.' }
        : null;
  }
}

export function mountChat(container, programId) {
  const subs = scope();
  const id = Number(programId);
  const elements = new Map(); // message id → element
  const dirty = new Set(); // message ids whose markdown needs a re-render this frame
  let frame = 0;
  let stick = true;
  let destroyed = false;
  let unseen = 0;

  // --- structure ---
  const top = h('div', { class: 'timeline-top' });
  const items = h('div', { class: 'timeline-items' });
  const scroller = h('div', { class: 'timeline', role: 'log', 'aria-label': 'Conversation', tabIndex: 0 }, top, items);
  const overlay = h('div', { class: 'timeline-state' });
  const jump = button('New activity', { icon: 'download', cls: 'jump-latest', onClick: () => scrollToBottom(true) });
  jump.hidden = true;
  const status = h('div', { class: 'status-line', hidden: true, 'aria-live': 'polite' });

  // What other programs and the Teams page do to this one. Made once and patched, so nothing jumps while typing.
  const banner = (cls, iconName, control) => {
    const text = h('span');
    const node = h('div', { class: ['team-banner', cls], role: 'status', hidden: true }, icon(iconName), text, control);
    return { node, show(line) {
      node.hidden = !line;
      setText(text, line);
    } };
  };
  const releaseBtn = button('Release messages', { icon: 'play', cls: 'small' });
  releaseBtn.addEventListener('click', () => act(releaseBtn, async () => {
    await api.post('/api/teams/release', { program_id: id });
    input.focus();
  }, { success: 'Messages are delivered again.', failure: 'Not released' }));
  const chainLink = h('a', { class: 'small', href: teamsHash({ page: 'messages' }), text: 'Open chain' });
  const holdBanner = banner('', 'hand', releaseBtn);
  const pauseBanner = banner('', 'pause', h('a', { class: 'small', href: teamsHash(), text: 'Open Teams' }));
  const wakeBanner = banner('is-wake', 'team', chainLink);

  const input = h('textarea', {
    class: 'composer-input', rows: 1, placeholder: 'Message…', 'aria-label': 'Message',
    spellcheck: true, autocomplete: 'off',
  });
  const sendBtn = button('Send', { icon: 'send', cls: 'primary', type: 'submit' });
  const picker = h('input', { type: 'file', class: 'attach-input', accept: ACCEPT, multiple: true, hidden: true, tabIndex: -1, 'aria-hidden': 'true' });
  const attachBtn = button('Attach images', {
    icon: 'image', cls: 'ghost', iconOnly: true, title: `Attach images (or paste or drop them here; up to ${MAX_ATTACHMENTS})`,
    onClick: () => picker.click(),
  });
  const attachList = h('div', { class: 'attach-list', role: 'list', 'aria-label': 'Attached images' });
  const attachWarning = h('p', { class: 'attach-warning', role: 'status', hidden: true }, icon('warn'), h('span', { text: NO_VISION_WARNING }));
  const attachTray = h('div', { class: 'attach-tray', hidden: true }, attachList, attachWarning);
  const dropVeil = h('div', { class: 'chat-drop' }, icon('image', 'big'), h('p', { text: 'Drop images to attach them' }));
  const stopBtn = button('Stop', { icon: 'stop', cls: 'danger', title: 'Stop the current run' });
  const pauseBtn = button('Pause', { icon: 'pause', cls: 'ghost' });
  const resetBtn = button('Reset conversation', { icon: 'reset', cls: 'ghost', iconOnly: true, title: 'Reset conversation (brain is kept)' });
  // Talk to text (speech.js): hold Ctrl+Space anywhere in the program view, or the microphone
  // button. The words go into the prompt at the cursor and are never sent by themselves.
  const talk = talkControl({
    scopeEl: container.closest('.program-view') || container,
    input,
    getSettings: () => state.speech,
    onText: (text, atCursor) => {
      if (!destroyed) {
        insertIntoPrompt(input, text, atCursor);
        return;
      }
      // The view was left while listening: what was heard joins the draft.
      const draft = drafts.get(id) || '';
      const next = spliceText(draft, draft.length, draft.length, text);
      if (next) drafts.set(id, next.value);
    },
  });
  const form = h('form', { class: 'composer' },
    attachTray,
    talk.indicator,
    h('div', { class: 'composer-box' }, attachBtn, input, talk.button, sendBtn, picker),
    h('div', { class: 'composer-row' },
      h('span', { class: 'hint composer-hint', text: 'Enter sends · Shift+Enter for a new line · hold Ctrl+Space to talk · paste or drop images to attach' }),
      h('span', { class: 'spacer' }), stopBtn, pauseBtn, resetBtn));
  const root = h('section', { class: 'chat' },
    h('div', { class: 'timeline-wrap' }, scroller, overlay, jump), holdBanner.node, pauseBanner.node, status, wakeBanner.node, form, dropVeil);
  add(container, root);

  // --- scrolling ---
  const atBottom = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < STICK_PX;

  function scrollToBottom(force = false) {
    if (force) stick = true;
    if (!stick) return;
    scroller.scrollTop = scroller.scrollHeight;
    unseen = 0;
    jump.hidden = true;
  }

  function noteActivity() {
    if (stick) {
      scrollToBottom();
    } else {
      unseen += 1;
      jump.hidden = false;
    }
  }

  scroller.addEventListener('scroll', () => {
    stick = atBottom();
    if (stick) {
      unseen = 0;
      jump.hidden = true;
    }
    if (scroller.scrollTop < TOP_TRIGGER_PX) fetchOlder();
  }, { passive: true });

  // Content growing (stream text, images loading, cards expanding) keeps the bottom pinned
  // only while the user is already there.
  const resizeObserver = new ResizeObserver(() => {
    if (stick) scroller.scrollTop = scroller.scrollHeight;
  });
  resizeObserver.observe(items);
  resizeObserver.observe(scroller);

  // --- rendering ---
  function setOverlay(kind, text = '', retry = null) {
    clear(overlay);
    overlay.className = `timeline-state ${kind ? `is-${kind}` : ''}`;
    overlay.hidden = !kind;
    if (kind === 'loading') {
      add(overlay, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: text || 'Loading conversation…' }));
    } else if (kind === 'error') {
      add(overlay, icon('warn', 'big'), h('p', { class: 'error-text', text }),
        retry ? button('Retry', { icon: 'restart', onClick: retry }) : null);
    } else if (kind === 'empty') {
      const program = getProgram(id);
      add(overlay, h('div', { class: 'empty-state' },
        avatar(program, 'xl'),
        h('h2', { text: program ? `${program.name} is on the grid` : 'Program' }),
        h('p', { class: 'muted', text: program?.role || 'Give this program its first task.' }),
        h('p', { class: 'hint', text: 'Type a task below. Watch the work on the live desktop to the right, and take control any time.' })));
    }
  }

  function renderTop() {
    const cache = timeline(id);
    clear(top);
    if (!cache.loaded || !cache.list.length) return;
    if (cache.hasMore) {
      add(top, button('Load earlier messages', { cls: 'ghost small', onClick: fetchOlder }));
    } else {
      add(top, h('span', { class: 'timeline-origin', text: 'Start of conversation' }));
    }
  }

  /** First visible message and where it sits, so a re-render can put it back. */
  function captureAnchor() {
    const top = scroller.getBoundingClientRect().top;
    for (const [mid, el] of elements) {
      const rect = el.getBoundingClientRect();
      if (rect.bottom > top) return { mid, offset: rect.top - top };
    }
    return null;
  }

  function restoreAnchor(anchor) {
    const el = anchor && elements.get(anchor.mid);
    if (!el) return false;
    const top = scroller.getBoundingClientRect().top;
    scroller.scrollTop += (el.getBoundingClientRect().top - top) - anchor.offset;
    return true;
  }

  function renderAll() {
    const cache = timeline(id);
    const program = getProgram(id);
    // A refresh while the user is reading history must not move what they are looking at.
    const anchor = stick ? null : captureAnchor();
    elements.clear();
    dirty.clear();
    clear(items);
    const fragment = document.createDocumentFragment();
    for (const message of cache.list) {
      const el = renderMessage(message, program);
      elements.set(message.id, el);
      add(fragment, el);
    }
    add(items, fragment);
    renderTop();
    if (cache.error && !cache.list.length) setOverlay('error', errorText(cache.error), () => reload());
    else if (cache.loaded && !cache.list.length) setOverlay('empty');
    else if (!cache.loaded && !cache.list.length) setOverlay('loading');
    else setOverlay('');
    if (!restoreAnchor(anchor)) scrollToBottom(true);
    maybeFill();
  }

  function appendMessage(message) {
    if (elements.has(message.id)) {
      updateMessage(message);
      return;
    }
    const el = renderMessage(message, getProgram(id));
    elements.set(message.id, el);
    // Almost always the newest; keep order if an older id arrives late.
    let after = null;
    for (const node of Array.from(items.children).reverse()) {
      if (Number(node.dataset.mid) < message.id) {
        after = node;
        break;
      }
    }
    if (after) after.after(el);
    else if (items.firstChild && Number(items.firstChild.dataset.mid) > message.id) items.prepend(el);
    else add(items, el);
    setOverlay('');
    noteActivity();
  }

  function updateMessage(message) {
    const prev = elements.get(message.id);
    if (!prev) return;
    dirty.delete(message.id);
    const el = renderMessage(message, getProgram(id), prev);
    elements.set(message.id, el);
    prev.replaceWith(el);
    if (stick) scrollToBottom();
  }

  function flushDirty() {
    frame = 0;
    const cache = timeline(id);
    for (const mid of dirty) {
      const message = cache.byId.get(mid);
      const el = elements.get(mid);
      if (!message || !el) continue;
      if (!el.refs?.body) {
        updateMessage(message);
        continue;
      }
      setMarkdown(el.refs.body, message.content || '');
      const hasContent = Boolean((message.content || '').trim());
      el.refs.body.hidden = !hasContent;
      if (hasContent) el.classList.remove('is-thinking-only');
      el.hidden = false;
      el.classList.add('is-streaming');
      el.querySelector('.typing')?.remove();
      if (message.content && el.refs.thinking) {
        el.refs.thinking.details.classList.remove('is-live');
      }
    }
    dirty.clear();
    if (stick) scroller.scrollTop = scroller.scrollHeight;
  }

  function applyDelta(message, field) {
    const el = elements.get(message.id);
    if (!el) return;
    if (field === 'reasoning') {
      if (!el.refs?.thinking) {
        // First reasoning chunk: rebuild once so the thinking block exists.
        updateMessage(message);
      } else {
        el.refs.thinking.text.textContent = message.reasoning;
        const size = el.refs.thinking.details.querySelector('.thinking-size');
        if (size) size.textContent = `${message.reasoning.length} chars`;
      }
      if (!stick) noteActivityQuiet();
      return;
    }
    dirty.add(message.id);
    if (!frame) frame = window.requestAnimationFrame(flushDirty);
    if (!stick) noteActivityQuiet();
  }

  function noteActivityQuiet() {
    jump.hidden = false;
  }

  // --- data ---
  async function reload() {
    const cache = timeline(id);
    if (!cache.list.length) setOverlay('loading');
    try {
      await loadLatest(id, { force: true });
    } catch {
      /* rendered from cache.error by the 'reset' event */
    }
  }

  let olderBusy = false;
  async function fetchOlder() {
    const cache = timeline(id);
    if (olderBusy || destroyed || !cache.loaded || !cache.hasMore) return;
    olderBusy = true;
    replace(top, h('div', { class: 'spinner small' }));
    try {
      await loadOlder(id);
    } catch (err) {
      replace(top, h('span', { class: 'error-text small', text: errorText(err) }),
        button('Retry', { cls: 'ghost small', onClick: fetchOlder }));
      olderBusy = false;
      return;
    }
    olderBusy = false;
    renderTop();
    maybeFill();
  }

  /** If the loaded page does not fill the viewport, keep pulling history. */
  function maybeFill() {
    const cache = timeline(id);
    if (cache.loaded && cache.hasMore && scroller.scrollHeight <= scroller.clientHeight + TOP_TRIGGER_PX) fetchOlder();
  }

  function prepend(messages) {
    if (!messages.length) return;
    const program = getProgram(id);
    const beforeHeight = scroller.scrollHeight;
    const beforeTop = scroller.scrollTop;
    const fragment = document.createDocumentFragment();
    for (const message of messages) {
      if (elements.has(message.id)) continue;
      const el = renderMessage(message, program);
      elements.set(message.id, el);
      add(fragment, el);
    }
    items.prepend(fragment);
    // Keep what the user was reading exactly where it was.
    scroller.scrollTop = beforeTop + (scroller.scrollHeight - beforeHeight);
  }

  subs.on('timeline', (change) => {
    if (change.programId !== id || destroyed) return;
    switch (change.type) {
      case 'reset':
        renderAll();
        break;
      case 'append':
        appendMessage(change.message);
        break;
      case 'prepend':
        prepend(change.messages);
        break;
      case 'update':
        updateMessage(change.message);
        break;
      case 'remove': {
        // A streamed bubble that turned out to be empty (message.deleted).
        const gone = elements.get(change.messageId);
        elements.delete(change.messageId);
        dirty.delete(change.messageId);
        if (gone) gone.remove();
        if (!timeline(id).list.length) setOverlay('empty');
        break;
      }
      case 'delta':
        applyDelta(change.message, change.field);
        break;
      case 'stale':
        reload();
        break;
      default:
        break;
    }
  });

  // --- composer ---
  function grow() {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight + 2, MAX_INPUT_PX)}px`;
  }

  function refreshControls() {
    const program = getProgram(id);
    const line = statusLine(program);
    status.hidden = !line;
    if (line) {
      status.className = `status-line ${line.cls}${line.tracer ? ' has-tracer' : ''}`;
      replace(status, h('span', { class: 'dot' }), h('span', { class: 'status-text', text: line.text }));
    }
    if (!program) return;
    holdBanner.show(program.team_hold ? holdText(program.team_hold) : '');
    pauseBanner.show(unitPauseText(program));
    wakeBanner.show(wakeLine(program.team_run));
    const chainId = program.team_run?.chain_id;
    chainLink.hidden = chainId == null;
    if (chainId != null) chainLink.setAttribute('href', teamsHash({ page: 'messages', chainId }));
    const active = ACTIVE.has(program.status);
    stopBtn.hidden = !active;
    const paused = Boolean(program.paused) || program.status === 'paused';
    replace(pauseBtn, icon(paused ? 'play' : 'pause'), h('span', { class: 'btn-label', text: paused ? 'Resume' : 'Pause' }));
    pauseBtn.classList.toggle('warn', paused);
    // Paused with its unit: only the unit can be resumed, on the Teams page.
    const covered = Boolean((program.paused_by || []).length);
    pauseBtn.hidden = covered;
    input.placeholder = state.kill
      ? 'The grid is halted'
      : program.status === 'waiting_user' && program.control !== 'user'
        ? `Answer ${program.name}…`
        : program.status === 'working' || program.status === 'waiting_approval'
          ? `Steer ${program.name} while it works…`
          : `Message ${program.name}…`;
    sendBtn.disabled = state.kill;
    refreshVisionWarning();
  }

  // --- attached pictures ---
  const attached = () => draftImages.get(id) || [];

  /** Shown before sending, never blocking: the pictures still reach the program's inbox. */
  function refreshVisionWarning() {
    attachWarning.hidden = !attached().length || modelSeesImages(getProgram(id), state.providers) !== false;
  }

  function renderAttachments() {
    const list = attached();
    clear(attachList);
    list.forEach((item, index) => {
      const label = item.file.name || `Image ${index + 1}`;
      const remove = button(`Remove ${label}`, { icon: 'close', cls: 'attach-remove', iconOnly: true, onClick: () => removeAttachment(item) });
      // A picture that is on its way cannot be taken back: say so instead of pretending.
      remove.disabled = Boolean(item.sending);
      add(attachList, h('div', {
        class: ['attach-item', item.sending ? 'is-sending' : ''], role: 'listitem',
        title: `${label} · ${humanSize(item.file.size)}${item.sending ? ' · sending…' : ''}`,
      }, h('img', { class: 'attach-thumb', src: item.url, alt: label }), remove));
    });
    attachTray.hidden = !list.length;
    attachBtn.disabled = list.length >= MAX_ATTACHMENTS;
    refreshVisionWarning();
    if (stick) scrollToBottom();
  }

  function removeAttachment(item) {
    if (item.sending) return;
    dropDraftImages(id, [item]);
    renderAttachments();
    input.focus();
  }

  async function attachFiles(files) {
    if (!files.length) return;
    const vetted = await vetFiles(files, attached().length);
    if (destroyed) return;
    // Counted again now: another paste or drop may have been added while these were read.
    const { accepted, error } = fitToRoom(vetted.accepted, attached().length);
    const errors = error ? vetted.errors.concat(error) : vetted.errors;
    if (accepted.length) {
      // A local blob: URL is all a thumbnail needs (the CSP allows blob: images).
      draftImages.set(id, attached().concat(accepted.map((file) => ({ file, url: URL.createObjectURL(file), sending: false }))));
      renderAttachments();
    }
    for (const text of errors.slice(0, 3)) toast(text, { kind: 'error' });
  }

  picker.addEventListener('change', () => {
    const files = Array.from(picker.files || []);
    picker.value = ''; // so picking the same file again fires 'change'
    attachFiles(files);
  });
  input.addEventListener('paste', (e) => {
    const files = pastedImages(e.clipboardData);
    if (!files.length) return; // text (alone or beside a picture of it): the browser pastes it as usual
    e.preventDefault();
    attachFiles(files);
  });
  const carriesFiles = (e) => Array.from(e.dataTransfer?.types || []).includes('Files');
  let dragDepth = 0;
  root.addEventListener('dragenter', (e) => {
    if (!carriesFiles(e)) return;
    e.preventDefault();
    dragDepth += 1;
    root.classList.add('is-drag');
  });
  root.addEventListener('dragover', (e) => {
    if (!carriesFiles(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  });
  root.addEventListener('dragleave', () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) root.classList.remove('is-drag');
  });
  root.addEventListener('drop', (e) => {
    if (!carriesFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    root.classList.remove('is-drag');
    attachFiles(filesOf(e.dataTransfer));
  });

  /** This composer after a send() for its program ended (started here or in a view before it). */
  function settle(sentText, sentItems, ok) {
    if (ok) {
      // Only what was sent goes: text typed and pictures added while it was uploading stay.
      input.value = unsentText(input.value, sentText);
      if (input.value) drafts.set(id, input.value);
      else drafts.delete(id);
      dropDraftImages(id, sentItems);
      grow();
    } else {
      for (const item of sentItems) item.sending = false;
    }
    renderAttachments();
  }

  async function send() {
    const raw = input.value;
    const text = raw.trim();
    const items = attached().filter((item) => !item.sending).slice(0, MAX_ATTACHMENTS);
    const pictures = items.map((item) => item.file);
    if ((!text && !pictures.length) || sendBtn.classList.contains('is-busy')) return;
    for (const item of items) item.sending = true;
    if (items.length) renderAttachments();
    let ok = false;
    try {
      const res = await busy(sendBtn, () => (pictures.length
        ? api.postForm(`/api/programs/${id}/messages`, messageForm(text, pictures))
        : api.post(`/api/programs/${id}/messages`, { text })));
      ok = true;
      if (res?.message) addLocal(res.message);
      if (res?.attachments?.note) toast(res.attachments.note, { kind: 'error', timeout: 9000 });
    } catch (err) {
      toastError(err, 'Message not sent');
    }
    // The upload can outlive this view (the user opened another tab and came back): the
    // composer that is on screen now is the one to bring up to date.
    const live = composers.get(id);
    if (live) {
      live.settle(raw, items, ok);
    } else if (ok) {
      if (unsentText(drafts.get(id) || '', raw)) drafts.set(id, unsentText(drafts.get(id), raw));
      else drafts.delete(id);
      dropDraftImages(id, items);
    } else {
      for (const item of items) item.sending = false;
    }
    if (destroyed) return;
    if (ok) {
      stick = true;
      scrollToBottom(true);
    }
    refreshControls();
    input.focus();
  }

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    send();
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      send();
    }
  });
  input.addEventListener('input', () => {
    drafts.set(id, input.value);
    grow();
  });

  stopBtn.addEventListener('click', async () => {
    try {
      await busy(stopBtn, () => api.post(`/api/programs/${id}/stop`));
    } catch (err) {
      toastError(err, 'Stop failed');
    }
  });
  pauseBtn.addEventListener('click', async () => {
    const program = getProgram(id);
    const paused = Boolean(program?.paused) || program?.status === 'paused';
    try {
      await busy(pauseBtn, () => api.post(`/api/programs/${id}/${paused ? 'resume' : 'pause'}`));
    } catch (err) {
      toastError(err, paused ? 'Resume failed' : 'Pause failed');
    }
  });
  resetBtn.addEventListener('click', async () => {
    const program = getProgram(id);
    const yes = await confirmDialog({
      title: 'Reset conversation',
      message: `Start a new conversation with ${program?.name || 'this program'}?`,
      detail: 'The message history is cleared and any current run stops. Brain files, memory, resources and files on the desktop are kept.',
      confirmLabel: 'Reset',
      danger: true,
    });
    if (!yes) return;
    try {
      await busy(resetBtn, () => api.post(`/api/programs/${id}/reset`));
      dropTimeline(id);
      shots.forget(id); // the new conversation's rows can get the old ids
      await reload();
      toast('Conversation reset.', { kind: 'ok' });
    } catch (err) {
      toastError(err, 'Reset failed');
    }
  });

  // The badges of messages already shown, and the empty-conversation card (badge, name, role),
  // follow a new picture, name or colour.
  const badgeKey = (program) => `${program?.name}\n${program?.color}\n${program?.avatar_version || ''}\n${program?.role || ''}`;
  let shownBadge = badgeKey(getProgram(id));
  subs.on('program', (program) => {
    if (program.id !== id) return;
    refreshControls();
    const key = badgeKey(program);
    if (key === shownBadge) return;
    shownBadge = key;
    for (const old of items.querySelectorAll('.msg-who > .avatar')) old.replaceWith(avatar(program, 'sm'));
    if (!overlay.hidden && overlay.classList.contains('is-empty')) setOverlay('empty');
  });
  subs.on('kill', refreshControls);
  subs.on('providers', refreshVisionWarning);
  subs.on('speech', talk.refresh);

  // --- start ---
  input.value = drafts.get(id) || '';
  composers.set(id, { settle });
  renderAttachments();
  refreshControls();
  const cache = timeline(id);
  if (cache.loaded) {
    renderAll();
  } else {
    setOverlay('loading');
    reload();
  }
  window.requestAnimationFrame(() => {
    if (destroyed) return;
    grow();
    if (!window.matchMedia('(pointer: coarse)').matches) input.focus({ preventScroll: true });
  });

  return {
    destroy() {
      destroyed = true;
      talk.destroy();
      if (composers.get(id)?.settle === settle) composers.delete(id);
      subs.dispose();
      resizeObserver.disconnect();
      if (frame) window.cancelAnimationFrame(frame);
      root.remove();
    },
  };
}
