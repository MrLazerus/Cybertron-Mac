// Talk to text, the parts without DOM or network (SPEC §5 "Speech to text"): constants, the stored
// setting, key matching, where the words go in the prompt, what the browser can do. Tested on
// its own (tests/test_web_speech.py); speech.js does the listening.

export const HOLD_HINT = 'Hold to talk (Ctrl+Space)';
export const MIN_HOLD_MS = 250; // a shorter press is taken as a slip: nothing happens
export const MAX_RECORD_MS = 2 * 60 * 1000;
export const LIMIT_NOTICE = 'Stopped listening after 2 minutes. Hold again to say more.';
export const INSECURE_MESSAGE = 'The microphone only works when Cybertron is opened at 127.0.0.1 or over HTTPS';
export const NO_BROWSER_ENGINE = 'This browser has no built-in speech recognition (Firefox, for one). '
  + 'Choose the "Model provider" engine in Settings > Speech to text, or use Chrome or Edge.';
export const NO_RECORDER = 'This browser cannot record audio for speech to text.';
// Recording formats in order of preference; the grid and the transcription endpoints take all of them.
export const MIME_TYPES = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg'];
export const DEFAULT_SPEECH = Object.freeze({ engine: 'browser', provider_id: null, model: 'whisper-1', language: '' });

/** The stored choice with defaults (the server already validated it). */
export function normalizeSpeech(value) {
  const v = value && typeof value === 'object' ? value : {};
  return {
    engine: v.engine === 'provider' ? 'provider' : 'browser',
    provider_id: Number.isInteger(v.provider_id) ? v.provider_id : null,
    model: typeof v.model === 'string' && v.model ? v.model : DEFAULT_SPEECH.model,
    language: typeof v.language === 'string' ? v.language : '',
  };
}

/** The browser's speech recognition class, or null (Firefox). */
export function recognitionClass(win = globalThis) {
  return (win && (win.SpeechRecognition || win.webkitSpeechRecognition)) || null;
}

/** The first recording type the browser supports, '' to let it choose. */
export function pickMimeType(Recorder = globalThis.MediaRecorder) {
  if (!Recorder || typeof Recorder.isTypeSupported !== 'function') return '';
  return MIME_TYPES.find((type) => {
    try {
      return Recorder.isTypeSupported(type);
    } catch {
      return false;
    }
  }) || '';
}

/** Ctrl+Space and nothing else (no Shift, Alt or Meta). */
export function isTalkKey(e) {
  return Boolean(e) && e.ctrlKey && !e.altKey && !e.metaKey && !e.shiftKey && (e.code === 'Space' || e.key === ' ');
}

/** A keyup that ends a hold started with Ctrl+Space: Space or Control let go. */
export function endsTalk(e) {
  return Boolean(e) && (e.code === 'Space' || e.key === ' ' || e.key === 'Control');
}

/**
 * Put text between value[0..start) and value[end..]: a space is added on a side that touches a
 * word. Returns {value, caret} (caret right after what was inserted), or null for blank text.
 */
export function spliceText(value, start, end, text) {
  const clean = String(text || '').replace(/\s+/g, ' ').trim();
  if (!clean) return null;
  const before = value.slice(0, start);
  const after = value.slice(end);
  const lead = before && !/\s$/.test(before) ? ' ' : '';
  const trail = after && !/^\s/.test(after) ? ' ' : '';
  const insert = `${lead}${clean}${trail}`;
  return { value: before + insert + after, caret: before.length + insert.length };
}

/** Why talking cannot work here with this engine ('' when it can). */
export function unsupportedReason(engine, win = globalThis) {
  if (!win.isSecureContext) return INSECURE_MESSAGE;
  if (engine === 'provider') {
    if (!win.navigator?.mediaDevices?.getUserMedia || typeof win.MediaRecorder !== 'function') return NO_RECORDER;
    return '';
  }
  return recognitionClass(win) ? '' : NO_BROWSER_ENGINE;
}

