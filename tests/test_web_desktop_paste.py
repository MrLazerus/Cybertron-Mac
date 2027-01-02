"""Pasting into a desktop in the web UI: the rules of web/js/desktop-paste.js under Node (skipped
without it), and how desktop.js uses them (static)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from node_support import NODE_FILTER

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
sys.path.insert(0, str(ROOT / "common"))
from cybertron_common.clipboard import MAX_TEXT_BYTES  # noqa: E402

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const p = await import(pathToFileURL(`${process.argv[2]}/js/desktop-paste.js`).href);
const out = {};
const check = (name, ok, detail = '') => { out[name] = ok ? true : `FAILED ${detail}`; };
const key = (k, mods = {}) => ({ key: k, code: `Key${k.toUpperCase()}`, ctrlKey: false, metaKey: false, shiftKey: false, altKey: false, ...mods });
const ctrl = { ctrlKey: true };
const cmd = { metaKey: true };
out.limit = p.MAX_PASTE_TEXT_BYTES;
check('mac', p.isMac({ platform: 'MacIntel' }) && p.isMac({ userAgentData: { platform: 'macOS' } }) && !p.isMac({ platform: 'Win32' }) && !p.isMac({ platform: 'Linux x86_64' }));
check('shortcut', p.isPasteShortcut(key('v', ctrl), false) && p.isPasteShortcut(key('V', ctrl), false) && p.isPasteShortcut(key('v', cmd), true)
  && p.isPasteShortcut({ ...key('v', ctrl), key: 'м' }, false));
check('not_shortcut', !p.isPasteShortcut(key('v', ctrl), true) && !p.isPasteShortcut(key('v', cmd), false) && !p.isPasteShortcut(key('v'), false)
  && !p.isPasteShortcut(key('v', { ctrlKey: true, shiftKey: true }), false) && !p.isPasteShortcut(key('v', { ctrlKey: true, altKey: true }), false)
  && !p.isPasteShortcut({ ...key('v', ctrl), key: 'k' }, false));
check('copy', p.isDesktopCopy(key('c', ctrl)) && p.isDesktopCopy(key('x', ctrl)) && p.isDesktopCopy(key('C', { ctrlKey: true, shiftKey: true })) && !p.isDesktopCopy(key('c')) && !p.isDesktopCopy(key('v', ctrl)));

const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 13]);
const shot = new File([PNG], 'shot.png', { type: 'image/png' });
const transfer = (files, data) => ({ files, items: [], types: Object.keys(data), getData: (t) => data[t] || '' });
check('event_image', p.contentOf(transfer([shot], {})).image === shot);
check('event_text', p.contentOf(transfer([], { 'text/plain': 'a\r\nb\rc' })).text === 'a\nb\nc');
check('event_text_beside_picture', p.contentOf(transfer([shot], { 'text/plain': 'cell', 'text/html': '<b>cell</b>' })).text === 'cell');
check('event_nothing', p.contentOf(transfer([], {})) === null && p.contentOf(null) === null);
const item = (data) => ({ types: Object.keys(data), getType: async (t) => new Blob([data[t]], { type: t }) });
check('items_image', (await p.contentOfItems([item({ 'text/html': '<img>', 'image/png': PNG })])).image.type === 'image/png');
check('items_text', (await p.contentOfItems([item({ 'image/png': PNG, 'text/plain': 'cell' })])).text === 'cell');
check('items_nothing', (await p.contentOfItems([item({ 'text/html': 'x' })])) === null);

const sent = [];
globalThis.fetch = async (path, init) => { sent.push({ path, ...init }); return new Response('{"ok":true}', { headers: { 'Content-Type': 'application/json' } }); };
await p.sendToClipboard(3, { text: 'hi' });
await p.sendToClipboard(3, { image: new File([PNG], 'x', { type: 'image/bmp' }) });
check('request_text', sent[0].path === '/api/programs/3/clipboard' && sent[0].method === 'POST' && sent[0].body === '{"text":"hi"}' && sent[0].headers['X-Cybertron'] === '1');
check('request_image', sent[1].headers['Content-Type'] === 'image/png' && sent[1].headers['X-Cybertron'] === '1' && sent[1].body instanceof Blob);
const refusal = async (content) => p.sendToClipboard(3, content).then(() => '', (e) => e.message);
check('refuse_type', (await refusal({ image: new File(['<svg/>'], 'a.png', { type: 'image/png' }) })).includes('not a PNG'));
check('refuse_size', (await refusal({ image: { name: 'a.png', size: 10 * 1024 * 1024 + 1, slice: () => new Blob([PNG]) } })).includes('at most 10 MB'));
check('refuse_text', (await refusal({ text: 'é'.repeat(200001) })).includes('400,000') && (await refusal({ text: '' })).includes('no text'));
check('refused_not_sent', sent.length === 2);

const keys = (options) => { const log = []; p.pressPaste({ sendKey: (sym, code, down) => log.push(`${down ? '+' : '-'}${code}`) }, options); return log.join(' '); };
const chord = '+ControlLeft +KeyV -KeyV -ControlLeft';
check('keys', keys() === chord, keys());
check('keys_mac', keys({ mac: true }) === `-MetaLeft -MetaRight ${chord}`, keys({ mac: true }));
check('keys_held', keys({ ctrlHeld: true }) === `${chord} +ControlLeft`);
const said = p.pasteMessage('Ada', { image: shot }, { saved_path: '/home/a/x.png' }, false);
check('message', said.startsWith("Image copied to Ada's clipboard - press Ctrl+V in the desktop.") && said.includes('/home/a/x.png') && said.includes('until deleted'), said);
check('message_pressed', p.pasteMessage('Ada', { text: 'x' }, {}, true) === "Text copied to Ada's clipboard and pasted.");
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class RuleTests(unittest.TestCase):
    def test_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "harness.mjs"
            script.write_text(HARNESS, encoding="utf-8")
            run = subprocess.run(["node", *NODE_FILTER, str(script), str(WEB)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        results = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual(results.pop("limit"), MAX_TEXT_BYTES)
        for name, value in results.items():
            with self.subTest(name):
                self.assertIs(value, True, value)


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.src = (WEB / "js" / "desktop.js").read_text(encoding="utf-8")

    def test_shortcut_is_held_back_before_novnc_and_the_paste_event_is_left_alone(self):
        handler = self.src[self.src.index("screen.addEventListener('keydown'"):]
        handler = handler[:handler.index("}, true);")]
        self.assertLess(handler.index("if (!canPaste()) return;"), handler.index("e.stopImmediatePropagation();"))
        # preventDefault would cancel the paste event; only repeats and doubles are cancelled.
        self.assertEqual(handler.count("preventDefault"), 1)
        self.assertRegex(handler, r"if \(e\.repeat \|\| pasting \|\| pasteTimer\) \{\s*e\.preventDefault\(\);")

    def test_ctrl_v_is_pressed_only_after_the_clipboard_is_set_and_still_in_place(self):
        deliver = self.src[self.src.index("async function deliver("):self.src.index("async function pasteFromClipboard(")]
        self.assertLess(deliver.index("await sendToClipboard("), deliver.index("pressPaste("))
        self.assertIn("programId === id && gen === generation && canPaste()", deliver)
        self.assertIn("screen.contains(document.activeElement)", deliver)

    def test_hint_follows_the_mode(self):
        # desktopNewer changes only in the setter, which also shows or hides the hint.
        self.assertEqual(len(re.findall(r"desktopNewer = ", self.src)), 2)       # declaration, setter
        setter = self.src[self.src.index("function setDesktopNewer("):]
        self.assertIn("pasteHint.hidden = !desktopNewer;", setter[:setter.index("\n  }")])
        self.assertIn("if (!mine) setDesktopNewer(false);", self.src)
        stopped = self.src[self.src.index("// Not running: no viewer"):]
        self.assertIn("setDesktopNewer(false);", stopped[:stopped.index("applyControl();")])
        # A send that ends after the user left the window must not hide a newer copy.
        self.assertIn("else if (here && away === timesAway) setDesktopNewer(true);", self.src)

    def test_paste_aimed_elsewhere_is_left_alone(self):
        handler = self.src[self.src.index("document.addEventListener('paste'"):]
        handler = handler[:handler.index("}, true);")]
        self.assertLess(handler.index("if (!screen.contains(document.activeElement)) return;"), handler.index("e.preventDefault()"))

    def test_old_path_is_gone(self):
        self.assertIsNone(re.search(r"clipboardPasteFrom", self.src))


if __name__ == "__main__":
    unittest.main()
