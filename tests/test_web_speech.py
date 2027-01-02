"""Talk to text in the web UI (web/js/speech-model.js, speech.js, views/chat.js, views/settings.js).

Model tests run the real ES module under Node (>= 22), like tests/test_web_attachments.py, and are
skipped when Node is missing. Static tests read the sources.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from node_support import NODE_FILTER

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
for sub in ("common", "server"):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cybertron import api_speech, llm  # noqa: E402
from test_web_static import strip_js_comments  # noqa: E402

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const m = await import(pathToFileURL(`${web}/js/speech-model.js`).href);
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${detail}`; };

results.constants = { hint: m.HOLD_HINT, min: m.MIN_HOLD_MS, max: m.MAX_RECORD_MS, insecure: m.INSECURE_MESSAGE,
  mimes: m.MIME_TYPES, model: m.DEFAULT_SPEECH.model };

// the stored setting
check('normalize_default', JSON.stringify(m.normalizeSpeech(null)) === JSON.stringify({ engine: 'browser', provider_id: null, model: 'whisper-1', language: '' }));
check('normalize_values', JSON.stringify(m.normalizeSpeech({ engine: 'provider', provider_id: 3, model: 'w', language: 'de' }))
  === JSON.stringify({ engine: 'provider', provider_id: 3, model: 'w', language: 'de' }));
check('normalize_junk', m.normalizeSpeech({ engine: 'cloud', provider_id: '3', model: 5 }).engine === 'browser'
  && m.normalizeSpeech({ provider_id: '3' }).provider_id === null && m.normalizeSpeech({ model: '' }).model === 'whisper-1');

// Ctrl+Space and nothing else
const key = (over) => ({ code: 'Space', key: ' ', ctrlKey: true, altKey: false, metaKey: false, shiftKey: false, ...over });
check('key_ctrl_space', m.isTalkKey(key({})));
check('key_by_key_only', m.isTalkKey(key({ code: '' })) && m.isTalkKey(key({ key: 'Unidentified' })));
check('key_needs_ctrl', !m.isTalkKey(key({ ctrlKey: false })));
check('key_no_other_modifier', !m.isTalkKey(key({ shiftKey: true })) && !m.isTalkKey(key({ altKey: true })) && !m.isTalkKey(key({ metaKey: true })));
check('key_other_key', !m.isTalkKey(key({ code: 'KeyA', key: 'a' })) && !m.isTalkKey(null));
check('ends_on_space_or_control', m.endsTalk({ code: 'Space', key: ' ' }) && m.endsTalk({ code: 'ControlLeft', key: 'Control' })
  && !m.endsTalk({ code: 'KeyA', key: 'a' }));

// where the words go
const s = (value, start, end, text) => m.spliceText(value, start, end, text);
check('splice_empty_box', JSON.stringify(s('', 0, 0, ' hello  world ')) === JSON.stringify({ value: 'hello world', caret: 11 }));
check('splice_append_spaces', JSON.stringify(s('Open the', 8, 8, 'browser')) === JSON.stringify({ value: 'Open the browser', caret: 16 }));
check('splice_after_space', s('Open the ', 9, 9, 'browser').value === 'Open the browser');
check('splice_middle', JSON.stringify(s('Open browser', 4, 4, 'the')) === JSON.stringify({ value: 'Open the browser', caret: 8 }), JSON.stringify(s('Open browser', 4, 4, 'the')));
check('splice_replaces_selection', s('Open XYZ now', 5, 8, 'the browser').value === 'Open the browser now');
check('splice_newline_kept', s('Line one\n', 9, 9, 'two').value === 'Line one\ntwo');
check('splice_blank_is_nothing', s('abc', 3, 3, '   ') === null && s('abc', 3, 3, '') === null);

// recording type
const rec = (supported) => ({ isTypeSupported: (t) => supported.includes(t) });
check('mime_opus_first', m.pickMimeType(rec(['audio/webm', 'audio/webm;codecs=opus', 'audio/mp4'])) === 'audio/webm;codecs=opus');
check('mime_safari', m.pickMimeType(rec(['audio/mp4'])) === 'audio/mp4');
check('mime_ogg', m.pickMimeType(rec(['audio/ogg'])) === 'audio/ogg');
check('mime_none', m.pickMimeType(rec([])) === '' && m.pickMimeType(undefined) === '' && m.pickMimeType({}) === '');
check('mime_throws', m.pickMimeType({ isTypeSupported: () => { throw new Error('x'); } }) === '');

// what the browser can do
const Rec = function () {};
const win = (over) => ({ isSecureContext: true, navigator: { mediaDevices: { getUserMedia() {} } }, MediaRecorder: Rec, ...over });
check('support_insecure', m.unsupportedReason('browser', win({ isSecureContext: false, webkitSpeechRecognition: Rec })) === m.INSECURE_MESSAGE
  && m.unsupportedReason('provider', win({ isSecureContext: false })) === m.INSECURE_MESSAGE);
check('support_firefox', m.unsupportedReason('browser', win({})) === m.NO_BROWSER_ENGINE && m.NO_BROWSER_ENGINE.includes('Model provider'));
check('support_chrome', m.unsupportedReason('browser', win({ webkitSpeechRecognition: Rec })) === ''
  && m.unsupportedReason('browser', win({ SpeechRecognition: Rec })) === '');
check('support_provider', m.unsupportedReason('provider', win({})) === '');
check('support_no_recorder', m.unsupportedReason('provider', win({ MediaRecorder: undefined })) === m.NO_RECORDER);
check('recognition_class', m.recognitionClass({ webkitSpeechRecognition: Rec }) === Rec && m.recognitionClass({}) === null);

console.log(JSON.stringify(results));
"""


def _node() -> str | None:
    exe = shutil.which("node")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
        return exe if int(out.lstrip("v").split(".")[0]) >= 22 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class SpeechModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if not node:
            raise unittest.SkipTest("Node >= 22 is not installed")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS,
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError("harness failed:\n" + proc.stderr[-3000:])
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_every_check_passed(self):
        failed = {k: v for k, v in self.results.items() if isinstance(v, str) and v.startswith("FAILED")}
        self.assertEqual(failed, {})
        self.assertGreater(len(self.results), 25)

    def test_constants(self):
        c = self.results["constants"]
        self.assertEqual(c["hint"], "Hold to talk (Ctrl+Space)")
        self.assertEqual(c["min"], 250)
        self.assertEqual(c["max"], 120000)
        self.assertEqual(c["insecure"], "The microphone only works when Cybertron is opened at 127.0.0.1 or over HTTPS")
        self.assertEqual(c["mimes"], ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg"])
        self.assertEqual(c["model"], api_speech.DEFAULT_MODEL)
        for mime in c["mimes"]:                      # every type the UI records, the grid forwards
            self.assertIn(mime.split(";")[0], llm.AUDIO_EXTENSIONS)


def _read(rel: str) -> str:
    return (WEB / rel).read_text(encoding="utf-8")


def _code(rel: str) -> str:
    """The source without comments (so a comment cannot satisfy a check)."""
    return strip_js_comments(_read(rel))


class StaticTests(unittest.TestCase):
    def test_ctrl_space_is_handled_in_the_program_view(self):
        speech = _code("js/speech.js")
        self.assertIn("document.addEventListener('keydown', onKeyDown, true)", speech)
        self.assertIn("document.addEventListener('keyup', onKeyUp, true)", speech)
        self.assertIn("if (!isTalkKey(e) || e.isComposing || !inScope(e.target)) return;", speech)
        # no space is typed, auto-repeat is ignored
        self.assertRegex(speech, r"e\.preventDefault\(\);[^\n]*\n\s*swallowSpace = true;\n\s*if \(e\.repeat\) return;\n\s*begin\('key'\);")
        # Ctrl let go before Space: Space's auto-repeat types nothing
        self.assertIn("if (swallowSpace && isSpace(e)) {", speech)
        self.assertIn("if (source !== 'key' || !endsTalk(e)) return;", speech)
        # a quick release cancels without an error
        self.assertIn("if (!keep && performance.now() - startedAt < MIN_HOLD_MS) {", speech)
        # blur, a hidden tab and leaving the view stop and keep what was heard
        self.assertIn("window.addEventListener('blur', interrupt)", speech)
        self.assertIn("if (document.hidden) interrupt();", speech)
        self.assertRegex(speech, r"const interrupt = \(\) => \{\n\s*swallowSpace = false;\n\s*finish\(true\);")
        self.assertRegex(speech, r"destroy\(\) \{[^}]*finish\(true\);")
        for listener in ("'keydown', onKeyDown, true", "'keyup', onKeyUp, true", "'blur', interrupt",
                         "'visibilitychange', onVisibility"):
            self.assertIn(f"removeEventListener({listener})", speech)
        chat = _code("js/views/chat.js")
        self.assertIn("scopeEl: container.closest('.program-view') || container", chat)
        self.assertIn("talk.destroy();", chat)

    def test_text_goes_into_the_prompt_and_is_never_sent(self):
        speech = _code("js/speech.js")
        insert = re.search(r"export function insertIntoPrompt\(.*?\n\}\n", speech, re.S).group(0)
        for wanted in ("spliceText(value, start, end, text)", "textarea.value = next.value;",
                       "textarea.focus(", "textarea.setSelectionRange(next.caret, next.caret);",
                       "new Event('input'"):
            self.assertIn(wanted, insert)
        talk = re.search(r"export function talkControl\(.*", speech, re.S).group(0)
        for banned in ("send(", "requestSubmit", ".submit(", "/messages", "dispatchEvent(new KeyboardEvent"):
            self.assertNotIn(banned, talk, f"talk to text must not send: {banned}")
            self.assertNotIn(banned, insert)
        chat = _code("js/views/chat.js")
        on_text = re.search(r"onText: \(text, atCursor\) => \{.*?\n    \},", chat, re.S).group(0)
        self.assertIn("insertIntoPrompt(input, text, atCursor);", on_text)
        self.assertNotIn("send(", on_text)
        self.assertIn("drafts.set(id, next.value)", on_text)     # the view was left: the draft keeps it
        self.assertIn("atCursor = document.activeElement === input;", speech)

    def test_mic_button_and_indicator(self):
        speech = _code("js/speech.js")
        self.assertIn("button(HOLD_HINT, { icon: 'mic', cls: 'ghost talk-btn', iconOnly: true })", speech)
        self.assertIn("btn.setAttribute('aria-pressed', String(next === 'listening'));", speech)
        for event in ("'pointerdown'", "'pointerup', 'pointerleave', 'pointercancel'"):
            self.assertIn(event, speech)
        self.assertIn("btn.addEventListener('keydown'", speech)            # keyboard on the button
        self.assertIn("btn.setAttribute('aria-disabled', String(Boolean(reason)));", speech)
        self.assertIn("btn.title = reason || HOLD_HINT;", speech)
        self.assertIn("'Listening…'", speech)
        # only the label is announced, not the interim words
        self.assertIn("h('span', { class: 'talk-label', role: 'status', 'aria-live': 'polite'", speech)
        self.assertIn("h('span', { class: 'talk-interim', 'aria-hidden': 'true' })", speech)
        self.assertIn("h('div', { class: 'talk-indicator', hidden: true }", speech)
        self.assertIn("warnedUnsupported", speech)                         # one toast for Ctrl+Space
        chat = _code("js/views/chat.js")
        self.assertIn("h('div', { class: 'composer-box' }, attachBtn, input, talk.button, sendBtn, picker)", chat)
        self.assertIn("talk.indicator,", chat)
        self.assertIn("subs.on('speech', talk.refresh);", chat)
        self.assertIn("mic:", _read("js/dom.js"))
        css = _read("css/chat.css")
        self.assertIn(".talk-mic", css)
        self.assertRegex(css, r"\.talk-mic \{[^}]*animation: pulse")

    def test_engines(self):
        speech = _code("js/speech.js")
        for wanted in ("rec.continuous = true;", "rec.interimResults = true;",
                       "rec.lang = language || navigator.language || '';",
                       "navigator.mediaDevices.getUserMedia({ audio: true })",
                       "const mimeType = pickMimeType();",
                       "new MediaRecorder(stream, mimeType ? { mimeType } : undefined)",
                       "request('POST', '/api/transcribe', { body: blob, contentType: blob.type || 'audio/webm' })",
                       "MAX_RECORD_MS", "toast(LIMIT_NOTICE);", "track.stop()",
                       # the browser ending a session mid-hold: start again, or report at once
                       "carried = `${carried}${heard}${pending}`;", "rec.start();", "onFailure(name);",
                       "toast(micMessage(name), { kind: 'error' });"):
            self.assertIn(wanted, speech)
        model = _code("js/speech-model.js")
        self.assertIn("win.SpeechRecognition || win.webkitSpeechRecognition", model)
        self.assertIn("if (!win.isSecureContext) return INSECURE_MESSAGE;", model)
        self.assertIn("'audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg'", model)

    def test_settings_tab(self):
        settings = _code("js/views/settings.js")
        self.assertIn("{ id: 'speech', label: 'Speech to text', mount: speechTab }", settings)
        self.assertIn("api.put('/api/settings', { speech })", settings)
        self.assertIn("protocolOf(p) === 'openai'", settings)                 # no Claude providers
        self.assertIn("'Chrome sends audio to Google, Edge to Microsoft, Safari to Apple, for transcription.'", settings)
        self.assertIn("language.placeholder = value === 'provider' ? 'automatic' : (navigator.language || 'browser language');", settings)
        self.assertIn("'Audio goes from the grid to that provider; the API key never reaches the browser.'", settings)
        self.assertIn("window.isSecureContext ? null", settings)
        self.assertIn("['browser', 'Browser'", settings)
        self.assertIn("['provider', 'Model provider'", settings)
        store = _code("js/store.js")
        self.assertIn("case 'settings.updated':", store)
        self.assertIn("state.speech = normalizeSpeech(snap.speech);", store)


if __name__ == "__main__":
    unittest.main()
