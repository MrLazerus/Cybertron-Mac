// Talk to text for the chat prompt (SPEC §5 "Chat", "Speech to text").
//
// Hold Ctrl+Space (or the microphone button) to talk; on release the recognised text goes into the
// prompt at the cursor. It is never sent: the user reads it and presses Enter.
//
// Two engines, chosen grid-wide in Settings > Speech to text (state.speech, GET/PUT /api/settings):
//   browser   the browser's own SpeechRecognition (Chrome sends the audio to Google, Edge to
//             Microsoft, Safari to Apple); shows the words live while you talk. Missing in Firefox.
//   provider  MediaRecorder records; on release the recording is posted to POST /api/transcribe and
//             the grid forwards it to the chosen provider's /audio/transcriptions. The provider's API
//             key stays on the grid.
// Both need the microphone, which browsers only give to a secure context (127.0.0.1, localhost or
// HTTPS).

import { request, errorText } from './api.js';
import { h, icon, button } from './dom.js';
import { toast } from './modal.js';
import {
  HOLD_HINT, MIN_HOLD_MS, MAX_RECORD_MS, LIMIT_NOTICE, INSECURE_MESSAGE, isTalkKey, endsTalk, pickMimeType,
  recognitionClass, spliceText, unsupportedReason,
} from './speech-model.js';

/**
 * Insert recognised text into the prompt: at the cursor when atCursor (the box had the focus), else
 * appended. Focus goes to the box with the cursor after the text. Nothing is sent. Returns true if
 * text was inserted.
 */
export function insertIntoPrompt(textarea, text, atCursor = true) {
  const value = textarea.value;
  const start = atCursor ? textarea.selectionStart ?? value.length : value.length;
  const end = atCursor ? textarea.selectionEnd ?? start : value.length;
  const next = spliceText(value, start, end, text);
  if (!next) return false;
  textarea.value = next.value;
  textarea.focus({ preventScroll: true });
  textarea.setSelectionRange(next.caret, next.caret);
  // The chat keeps its draft and height in step through its 'input' listener.
  textarea.dispatchEvent(new Event('input', { bubbles: true }));
  return true;
}

/** POST a recording to the grid (provider engine) → the text. */
export async function transcribe(blob) {
  const res = await request('POST', '/api/transcribe', { body: blob, contentType: blob.type || 'audio/webm' });
  return res && typeof res.text === 'string' ? res.text : '';
}

function micMessage(name) {
  if (name === 'service-not-allowed') {
    return 'The browser\'s speech service is not available. In Safari, turn on Dictation (System Settings > Keyboard) '
      + 'and allow the microphone, or use the "Model provider" engine.';
  }
  if (name === 'NotAllowedError' || name === 'not-allowed' || name === 'SecurityError') {
    return 'The microphone is blocked for this page. Allow it in the browser (the icon in the address bar) and try again.';
  }
  if (name === 'NotFoundError' || name === 'audio-capture') return 'No microphone was found.';
  if (name === 'network') return 'The browser could not reach its speech service. Check the connection, or use the "Model provider" engine.';
  if (name === 'language-not-supported') return 'The browser does not recognise speech in this language. Check Settings > Speech to text.';
  if (name === 'ended') return 'The browser stopped listening. Hold Ctrl+Space again to go on.';
  return `Speech to text failed (${name}).`;
}

/**
 * The browser engine: live interim text, the words on stop. The browser ends a session by itself
 * (after a silence, at its own time limit); while the hold lasts it is started again, keeping what
 * was heard. A real error ends the hold at once through onFailure(name).
 */
const MAX_QUIET_RESTARTS = 10; // restarts in a row without a result: the browser will not listen

function browserSession({ language, onInterim, onFailure }) {
  const Recognition = recognitionClass();
  const rec = new Recognition();
  rec.continuous = true;
  rec.interimResults = true;
  rec.lang = language || navigator.language || '';
  let carried = ''; // what earlier, browser-ended runs of this hold heard
  let heard = '';
  let pending = '';
  let failure = null;
  let stopping = false;
  let restarts = 0;
  let finish;
  const ended = new Promise((resolve) => {
    finish = resolve;
  });
  const text = () => `${carried}${heard}${pending}`.trim();
  const fail = (name) => {
    if (failure) return;
    failure = name;
    if (!stopping) onFailure(name); // after a release, stop() reports it
  };
  rec.onresult = (e) => {
    restarts = 0;
    heard = '';
    pending = '';
    for (let i = 0; i < e.results.length; i += 1) {
      const result = e.results[i];
      if (result.isFinal) heard += result[0].transcript;
      else pending += result[0].transcript;
    }
    onInterim(text());
  };
  rec.onerror = (e) => {
    if (e.error !== 'no-speech' && e.error !== 'aborted') fail(e.error);
  };
  rec.onend = () => {
    if (stopping || failure) {
      finish();
      return;
    }
    // Ended by the browser while the key is still held: go on listening.
    carried = `${carried}${heard}${pending}`;
    if (carried && !/\s$/.test(carried)) carried += ' ';
    heard = '';
    pending = '';
    restarts += 1;
    if (restarts > MAX_QUIET_RESTARTS) {
      fail('ended');
      finish();
      return;
    }
    try {
      rec.start();
    } catch {
      fail('ended');
      finish();
    }
  };
  return {
    live: true,
    async start() {
      rec.start();
    },
    async stop() {
      stopping = true;
      try {
        rec.stop();
      } catch {
        /* already ended */
      }
      await ended;
      if (failure) throw new Error(micMessage(failure));
      // Words still pending when the browser stopped count too: they were said.
      return text();
    },
    cancel() {
      stopping = true;
      try {
        rec.abort();
      } catch {
        /* already ended */
      }
    },
  };
}

/** The provider engine: record with MediaRecorder, transcribe on the grid. */
function recorderSession() {
  let stream = null;
  let recorder = null;
  const chunks = [];
  let stopped = null;
  let cancelled = false;
  const release = () => {
    if (stream) for (const track of stream.getTracks()) track.stop();
    stream = null;
  };
  return {
    live: false,
    async start() {
      if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) throw new Error(INSECURE_MESSAGE);
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      } catch (err) {
        throw new Error(micMessage(err && err.name));
      }
      if (cancelled) {
        // Let go while the browser was still asking for the microphone.
        release();
        return;
      }
      const mimeType = pickMimeType();
      recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
      stopped = new Promise((resolve) => recorder.addEventListener('stop', resolve, { once: true }));
      recorder.addEventListener('dataavailable', (e) => {
        if (e.data && e.data.size) chunks.push(e.data);
      });
      recorder.start(1000);
    },
    async stop() {
      if (!recorder) {
        release();
        return '';
      }
      if (recorder.state !== 'inactive') recorder.stop();
      await stopped;
      release();
      const blob = new Blob(chunks, { type: recorder.mimeType || chunks[0]?.type || 'audio/webm' });
      chunks.length = 0;
      if (!blob.size) return '';
      return transcribe(blob);
    },
    cancel() {
      cancelled = true;
      try {
        if (recorder && recorder.state !== 'inactive') recorder.stop();
      } catch {
        /* already stopped */
      }
      chunks.length = 0;
      release();
    },
  };
}

export function createSession(engine, { language = '', onInterim = () => {}, onFailure = () => {} } = {}) {
  return engine === 'provider' ? recorderSession() : browserSession({ language, onInterim, onFailure });
}

let warnedUnsupported = false; // Ctrl+Space where talking cannot work: one toast per page load

/**
 * Hold-to-talk for one chat composer.
 *   scopeEl      where Ctrl+Space counts (the program view; the prompt box included)
 *   input        the prompt textarea
 *   getSettings  () => state.speech
 *   onText       (text, atCursor) => put the words into the prompt (never send them)
 * Returns {button, indicator, refresh(), destroy()}. Leaving the view, the window losing focus or
 * the tab being hidden while listening stops and keeps what was heard.
 */
export function talkControl({ scopeEl, input, getSettings, onText }) {
  const btn = button(HOLD_HINT, { icon: 'mic', cls: 'ghost talk-btn', iconOnly: true });
  btn.setAttribute('aria-pressed', 'false');
  // Only the label is a live region: the interim words change several times a second, and the
  // final text lands in the prompt anyway.
  const label = h('span', { class: 'talk-label', role: 'status', 'aria-live': 'polite', text: 'Listening…' });
  const interim = h('span', { class: 'talk-interim', 'aria-hidden': 'true' });
  const indicator = h('div', { class: 'talk-indicator', hidden: true },
    h('span', { class: 'talk-mic' }, icon('mic')), label, interim);

  let phase = 'idle'; // idle | listening | finishing
  let session = null;
  let starting = null;
  let source = ''; // key | pointer | button: what has to be let go
  let startedAt = 0;
  let atCursor = false;
  let limitTimer = 0;
  let dead = false;
  let swallowSpace = false; // Ctrl let go first: Space's auto-repeat must not type spaces

  function show(next, text = '') {
    phase = next;
    indicator.hidden = next === 'idle';
    indicator.classList.toggle('is-finishing', next === 'finishing');
    btn.classList.toggle('is-on', next === 'listening');
    btn.setAttribute('aria-pressed', String(next === 'listening'));
    label.textContent = next === 'finishing'
      ? (getSettings().engine === 'provider' ? 'Transcribing…' : 'Finishing…')
      : 'Listening…';
    interim.textContent = text;
  }

  function reset() {
    window.clearTimeout(limitTimer);
    session = null;
    starting = null;
    source = '';
    show('idle');
  }

  /** The button looks unavailable (not disabled: its tooltip must still say why) when talking cannot work. */
  function refresh() {
    const reason = unsupportedReason(getSettings().engine, window);
    btn.setAttribute('aria-disabled', String(Boolean(reason)));
    btn.classList.toggle('is-unavailable', Boolean(reason));
    btn.title = reason || HOLD_HINT;
  }

  function begin(from) {
    if (phase !== 'idle' || dead) return;
    const settings = getSettings();
    const reason = unsupportedReason(settings.engine, window);
    if (reason) {
      if (from !== 'key' || !warnedUnsupported) toast(reason, { kind: 'error' });
      if (from === 'key') warnedUnsupported = true;
      return;
    }
    source = from;
    atCursor = document.activeElement === input;
    startedAt = performance.now();
    const current = createSession(settings.engine, {
      language: settings.language,
      onInterim: (text) => {
        // The end of what was said is what matters while talking.
        if (session === current && phase === 'listening') interim.textContent = text.length > 160 ? `…${text.slice(-160)}` : text;
      },
      onFailure: (name) => {
        // The browser stopped listening mid-hold (mic blocked, network...): say so now.
        if (session !== current || phase !== 'listening') return;
        current.cancel();
        reset();
        toast(micMessage(name), { kind: 'error' });
      },
    });
    session = current;
    show('listening');
    starting = current.start().catch((err) => {
      if (session !== current) return;
      current.cancel();
      reset();
      toast(errorText(err), { kind: 'error' });
    });
    limitTimer = window.setTimeout(() => {
      if (session !== current || phase !== 'listening') return;
      toast(LIMIT_NOTICE);
      finish(true);
    }, MAX_RECORD_MS);
  }

  /** Stop listening and insert what was heard. A hold shorter than MIN_HOLD_MS is dropped unless keep. */
  async function finish(keep = false) {
    if (phase !== 'listening' || !session) return;
    const current = session;
    const pending = starting;
    const cursor = atCursor;
    if (!keep && performance.now() - startedAt < MIN_HOLD_MS) {
      current.cancel();
      reset();
      return;
    }
    window.clearTimeout(limitTimer);
    show('finishing', interim.textContent);
    try {
      await pending;
      if (session !== current) return; // it could not start (already reported)
      const text = await current.stop();
      if (text) onText(text, cursor);
    } catch (err) {
      toast(errorText(err), { kind: 'error' });
    } finally {
      if (session === current) reset();
    }
  }

  const inScope = (target) => !document.querySelector('dialog[open]')
    && (target === document.body || target === document.documentElement || scopeEl.contains(target));

  const isSpace = (e) => e.code === 'Space' || e.key === ' ';
  function onKeyDown(e) {
    if (swallowSpace && isSpace(e)) {
      e.preventDefault();
      return;
    }
    if (!isTalkKey(e) || e.isComposing || !inScope(e.target)) return;
    e.preventDefault(); // no space typed into the prompt
    swallowSpace = true;
    if (e.repeat) return;
    begin('key');
  }
  function onKeyUp(e) {
    if (swallowSpace && isSpace(e)) {
      swallowSpace = false;
      e.preventDefault();
    }
    if (source !== 'key' || !endsTalk(e)) return;
    e.preventDefault();
    finish();
  }
  const interrupt = () => {
    swallowSpace = false;
    finish(true);
  };
  const onVisibility = () => {
    if (document.hidden) interrupt();
  };
  document.addEventListener('keydown', onKeyDown, true);
  document.addEventListener('keyup', onKeyUp, true);
  window.addEventListener('blur', interrupt);
  document.addEventListener('visibilitychange', onVisibility);

  // Pointer: hold the button. Its default is prevented so the prompt keeps the focus and cursor.
  btn.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    begin('pointer');
  });
  for (const type of ['pointerup', 'pointerleave', 'pointercancel']) {
    btn.addEventListener(type, () => {
      if (source === 'pointer') finish();
    });
  }
  btn.addEventListener('contextmenu', (e) => e.preventDefault()); // a long touch is a hold, not a menu
  // Keyboard on the button itself: hold Space or Enter.
  const buttonKey = (e) => (e.key === ' ' || e.key === 'Enter') && !e.ctrlKey && !e.altKey && !e.metaKey;
  btn.addEventListener('keydown', (e) => {
    if (!buttonKey(e)) return;
    e.preventDefault();
    if (!e.repeat) begin('button');
  });
  btn.addEventListener('keyup', (e) => {
    if (!buttonKey(e) || source !== 'button') return;
    e.preventDefault();
    finish();
  });
  btn.addEventListener('blur', () => {
    if (source === 'button') finish(true);
  });

  refresh();
  return {
    button: btn,
    indicator,
    refresh,
    destroy() {
      dead = true;
      document.removeEventListener('keydown', onKeyDown, true);
      document.removeEventListener('keyup', onKeyUp, true);
      window.removeEventListener('blur', interrupt);
      document.removeEventListener('visibilitychange', onVisibility);
      finish(true);
    },
  };
}
