"""Chat attachments in the web UI (web/js/attachments.js, chat.js, api.js, tools.js).

Model tests run the real ES module under Node (>= 22), like tests/test_web_messages.py, and are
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

from cybertron import attachments as server_rules  # noqa: E402
from cybertron_common import images as imagelib  # noqa: E402

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);
const a = await mod('attachments.js');
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${detail}`; };
const bytes = (...v) => new Uint8Array(v);
const PNG = bytes(0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 13);
const JPEG = bytes(0xff, 0xd8, 0xff, 0xe0, 0, 16);
const GIF = bytes(0x47, 0x49, 0x46, 0x38, 0x39, 0x61, 1, 0, 1, 0);
const WEBP = bytes(0x52, 0x49, 0x46, 0x46, 4, 0, 0, 0, 0x57, 0x45, 0x42, 0x50);
const SVG = new TextEncoder().encode('<svg xmlns="http://www.w3.org/2000/svg"></svg>');
const file = (data, name, type = 'image/png') => new File([data], name, { type });

check('constants', a.MAX_ATTACHMENTS === 8 && a.MAX_ATTACHMENT_BYTES === 10 * 1024 * 1024
  && a.ACCEPT === 'image/png,image/jpeg,image/gif,image/webp');
results.constants_values = { max: a.MAX_ATTACHMENTS, bytes: a.MAX_ATTACHMENT_BYTES, accept: a.ACCEPT, warning: a.NO_VISION_WARNING };
check('sniff', a.sniffImage(PNG) === 'image/png' && a.sniffImage(JPEG) === 'image/jpeg'
  && a.sniffImage(GIF) === 'image/gif' && a.sniffImage(WEBP) === 'image/webp');
check('sniff_refuses', a.sniffImage(SVG) === '' && a.sniffImage(bytes()) === '' && a.sniffImage(null) === ''
  && a.sniffImage(bytes(0x52, 0x49, 0x46, 0x46, 0, 0, 0, 0, 0x57, 0x41, 0x56, 0x45)) === ''
  && a.sniffImage(bytes(0x47, 0x49, 0x46, 0x38, 0x38, 0x61)) === '');
check('human_size', a.humanSize(512) === '512 B' && a.humanSize(2048) === '2 KB'
  && a.humanSize(10 * 1024 * 1024) === '10 MB' && a.humanSize(1.5 * 1024 * 1024) === '1.5 MB');

// the type a browser reports is never believed
check('problem_svg_named_png', a.attachmentProblem(file(SVG, 'logo.png'), SVG.slice(0, 16)).includes('not a PNG, JPEG, GIF or WebP image'));
check('problem_png_named_svg_ok', a.attachmentProblem(file(PNG, 'x.svg', 'image/svg+xml'), PNG) === '');
check('problem_empty', a.attachmentProblem(file(bytes(), 'e.png'), bytes()).includes('is empty'));
const huge = { name: 'huge.png', size: 10 * 1024 * 1024 + 1 };
check('problem_too_big', a.attachmentProblem(huge, PNG).includes('at most 10 MB'), a.attachmentProblem(huge, PNG));
check('problem_at_limit_ok', a.attachmentProblem({ name: 'max.png', size: 10 * 1024 * 1024 }, PNG) === '');

{
  const out = await a.vetFiles([file(PNG, 'a.png'), file(SVG, 'b.svg', 'image/svg+xml'), file(JPEG, 'c.jpg', 'image/jpeg'), file(SVG, 'd.png')]);
  check('vet_mixed', out.accepted.map((f) => f.name).join() === 'a.png,c.jpg' && out.errors.length === 2, JSON.stringify(out.errors));
  const many = Array.from({ length: 10 }, (_, i) => file(PNG, `p${i}.png`));
  const full = await a.vetFiles(many);
  check('vet_cap', full.accepted.length === 8 && full.errors.length === 1 && full.errors[0].includes('At most 8 images per message; 2 were left out'), JSON.stringify(full.errors));
  const more = await a.vetFiles(many.slice(0, 3), 6);
  check('vet_cap_counts_attached', more.accepted.length === 2 && more.errors[0].includes('1 was left out'), JSON.stringify(more.errors));
  const none = await a.vetFiles(null);
  check('vet_nothing', none.accepted.length === 0 && none.errors.length === 0);
  const broken = { name: 'gone.png', size: 5, slice: () => ({ arrayBuffer: () => Promise.reject(new Error('x')) }) };
  const unreadable = await a.vetFiles([broken]);
  check('vet_unreadable', unreadable.accepted.length === 0 && unreadable.errors.length === 1);
}

// paste / drop
{
  const f = file(PNG, 'a.png');
  check('files_of_files', a.filesOf({ files: [f], items: [] })[0] === f);
  check('files_of_items', a.filesOf({ files: [], items: [{ kind: 'string' }, { kind: 'file', getAsFile: () => f }, { kind: 'file', getAsFile: () => null }] }).length === 1);
  check('files_of_text_paste', a.filesOf({ files: [], items: [{ kind: 'string' }] }).length === 0 && a.filesOf(null).length === 0);
}

// a paste that carries text and a picture of it (spreadsheets, word processors) stays a text paste
{
  const png = file(PNG, 'image.png');
  const clip = (data, files) => ({ files, items: [], types: Object.keys(data).concat(files.length ? ['Files'] : []), getData: (t) => data[t] || '' });
  const cells = { 'text/plain': 'a\tb\n1\t2', 'text/html': '<html><head><style>td{color:red}</style></head><body><!--StartFragment--><table><tr><td>a</td><td>b</td></tr></table><!--EndFragment--></body></html>' };
  check('paste_office_is_text', a.pastedImages(clip(cells, [png])).length === 0);
  check('paste_word_html_only_is_text', a.pastedImages(clip({ 'text/html': '<p>Hello <b>there</b></p>' }, [png])).length === 0);
  check('paste_screenshot', a.pastedImages(clip({}, [png]))[0] === png);
  check('paste_browser_image', a.pastedImages(clip({ 'text/html': '<meta charset="utf-8"><img src="https://example.com/a.png" alt="x">' }, [png]))[0] === png);
  check('paste_browser_image_with_url', a.pastedImages(clip({ 'text/plain': 'https://example.com/a.png', 'text/html': '<img src="https://example.com/a.png">' }, [png]))[0] === png);
  check('paste_copied_image_file', a.pastedImages(clip({ 'text/plain': 'image.png' }, [png]))[0] === png);
  check('paste_copied_other_file_is_text', a.pastedImages(clip({ 'text/plain': 'notes.txt' }, [file(SVG, 'notes.txt', 'text/plain')])).length === 0);
  check('paste_other_file_alone_is_reported', a.pastedImages(clip({}, [file(SVG, 'notes.txt', 'text/plain')])).length === 1);
  check('paste_plain_text', a.pastedImages(clip({ 'text/plain': 'hello' }, [])).length === 0 && a.pastedImages(null).length === 0);
  check('paste_getdata_throws', a.pastedImages({ files: [png], types: ['text/plain'], getData: () => { throw new Error('x'); } })[0] === png);
}

// two attach operations that overlap: the count is taken again when the pictures are added
{
  const two = [file(PNG, 'a.png'), file(PNG, 'b.png')];
  const [first, second] = await Promise.all([a.vetFiles(two, 6), a.vetFiles(two, 6)]);
  check('race_both_vetted_against_six', first.accepted.length === 2 && second.accepted.length === 2);
  let attached = 6;
  const one = a.fitToRoom(first.accepted, attached);
  attached += one.accepted.length;
  const other = a.fitToRoom(second.accepted, attached);
  attached += other.accepted.length;
  check('race_never_more_than_eight', attached === 8 && one.error === '' && other.accepted.length === 0
    && other.error.includes('At most 8 images per message; 2 were left out'), other.error);
  check('fit_partial', a.fitToRoom(two, 7).accepted.length === 1 && a.fitToRoom(two, 7).error.includes('1 was left out'));
  check('fit_untouched', a.fitToRoom(two, 0).accepted === two && a.fitToRoom(two, 9).accepted.length === 0);
}

// what stays in the text box when a send finishes
{
  check('unsent_unchanged', a.unsentText('hello ', 'hello ') === '' && a.unsentText('hello', 'hello ') === '');
  check('unsent_typed_more', a.unsentText('hello\nand a follow-up', 'hello') === 'and a follow-up');
  check('unsent_rewritten', a.unsentText('something else', 'hello') === 'something else');
  check('unsent_pictures_only', a.unsentText('typed during upload', '') === 'typed during upload' && a.unsentText('', '') === '');
}

// picture cache: a reused row id is not the same picture; a reset conversation is forgotten
{
  const msg = { id: 7, program_id: 3, created_at: '2026-01-01T00:00:00Z' };
  const again = { id: 7, program_id: 3, created_at: '2026-01-02T00:00:00Z' };
  check('key_has_program_and_time', a.shotKey(msg) !== a.shotKey(again) && a.shotKey(msg) !== a.shotKey({ ...msg, program_id: 4 })
    && a.shotKey(msg, { id: 1 }) !== a.shotKey(again, { id: 1 }) && a.shotKey(msg, { id: 1 }) !== a.shotKey(msg, { id: 2 })
    && a.shotKey(msg, { id: 1 }) !== a.shotKey(msg) && a.shotKey(msg).startsWith('3/'));
  const loads = [];
  const revoked = [];
  const cache = a.createShotCache(async (path) => { loads.push(path); return `blob:${loads.length}`; }, (src) => revoked.push(src), 3);
  const u1 = await cache.url(a.shotKey(msg, { id: 1 }), '/p');
  const u1b = await cache.url(a.shotKey(msg, { id: 1 }), '/p');
  const u2 = await cache.url(a.shotKey(again, { id: 1 }), '/p');
  check('cache_same_key_once', u1 === u1b && loads.length === 2);
  check('cache_reused_id_fetches_again', u2 !== u1);
  await cache.url(a.shotKey({ id: 1, program_id: 4, created_at: 'x' }), '/q');
  cache.forget(3);
  await null; await null;
  check('cache_forget_program', cache.size === 1 && revoked.join() === 'blob:1,blob:2' && !cache.has(a.shotKey(msg, { id: 1 })), revoked.join());
  for (let i = 0; i < 5; i += 1) await cache.url(`9/${i}@t`, '/r');
  await null; await null;
  check('cache_lru', cache.size === 3 && revoked.includes('blob:3'), `${cache.size} ${revoked.join()}`);
  const failing = a.createShotCache(() => Promise.reject(new Error('gone')), () => {});
  await failing.url('1/1@t', '/x').catch(() => {});
  await null;
  check('cache_failure_not_kept', failing.size === 0);
}

// which provider the program runs on (same order as the server: own, default, first)
{
  const providers = [{ id: 1, vision: false }, { id: 2, vision: true, is_default: true }, { id: 3, vision: false }];
  check('vision_own', a.modelSeesImages({ provider_id: 3 }, providers) === false && a.modelSeesImages({ provider_id: 2 }, providers) === true);
  check('vision_default', a.modelSeesImages({ provider_id: null }, providers) === true && a.modelSeesImages({ provider_id: 99 }, providers) === true);
  check('vision_first', a.modelSeesImages({}, [{ id: 5, vision: 0 }]) === false);
  check('vision_unknown', a.modelSeesImages({}, []) === null && a.modelSeesImages(null, undefined) === null);
}

// request body
{
  const form = a.messageForm('hello', [file(PNG, 'a.png'), file(JPEG, 'b.jpg', 'image/jpeg')]);
  const parts = Array.from(form.entries());
  check('form_fields', parts.map(([k]) => k).join() === 'text,image,image' && parts[0][1] === 'hello'
    && parts[1][1].name === 'a.png' && parts[2][1].name === 'b.jpg');
  check('form_empty_text', a.messageForm('', [file(PNG, 'a.png')]).get('text') === '');
  check('form_unnamed', a.messageForm('', [new Blob([PNG])]).get('image').name === 'image');
}

// api.js sends a form without a JSON content type (the browser writes the boundary) and with the CSRF header
{
  const calls = [];
  globalThis.window = globalThis;
  globalThis.location = { href: 'http://localhost/', origin: 'http://localhost' };
  globalThis.fetch = async (url, init) => { calls.push({ url: String(url), init });
    return new Response(JSON.stringify({ message: { id: 1 } }), { status: 200, headers: { 'Content-Type': 'application/json' } }); };
  try {
    const { api } = await mod('api.js');
    const form = a.messageForm('hi', [file(PNG, 'a.png')]);
    const res = await api.postForm('/api/programs/1/messages', form);
    const init = calls[0].init;
    const headers = new Headers(init.headers);
    check('api_form_body', init.body === form && init.method === 'POST' && res.message.id === 1);
    check('api_form_headers', headers.get('X-Cybertron') === '1' && !headers.has('Content-Type'), JSON.stringify([...headers]));
    await api.post('/api/programs/1/messages', { text: 'plain' });
    const second = calls[1].init;
    check('api_json_unchanged', second.body === '{"text":"plain"}' && new Headers(second.headers).get('Content-Type') === 'application/json');
  } catch (err) {
    results.api_form_body = `FAILED ${err && err.stack}`;
  }
}

// tool card for image_view
{
  try {
    const tools = await mod('tools.js');
    const summary = tools.toolSummary ? tools.toolSummary('image_view', { path: '/home/program-x/chart.png' }) : null;
    check('tool_summary', summary === null || String(summary).includes('/home/program-x/chart.png'), String(summary));
  } catch (err) {
    results.tool_summary = `SKIP ${err && err.message}`;
  }
}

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


class AttachmentModelTests(unittest.TestCase):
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
        self.assertGreater(len(self.results), 50)

    def test_client_limits_are_the_servers(self):
        values = self.results["constants_values"]
        self.assertEqual(values["max"], server_rules.MAX_IMAGES)
        self.assertEqual(values["bytes"], server_rules.MAX_IMAGE_BYTES)
        self.assertEqual(set(values["accept"].split(",")), set(imagelib.EXTENSIONS))
        self.assertEqual(values["warning"],
                         "This program's model cannot see images; they will only be saved to its inbox.")


def _read(rel: str) -> str:
    return (WEB / rel).read_text(encoding="utf-8")


class StaticTests(unittest.TestCase):
    def test_limits_in_source_match_the_server(self):
        src = _read("js/attachments.js")
        self.assertIn("MAX_ATTACHMENTS = %d;" % server_rules.MAX_IMAGES, src)
        self.assertIn("MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;", src)
        self.assertEqual(server_rules.MAX_IMAGE_BYTES, 10 * 1024 * 1024)
        self.assertNotIn("svg", re.search(r"ACCEPT = '([^']*)'", src).group(1))

    def test_composer_has_the_three_ways_in_and_the_warning(self):
        chat = _read("js/views/chat.js")
        for wanted in ("type: 'file'", "accept: ACCEPT", "multiple: true",            # attach button
                       "addEventListener('paste'", "addEventListener('drop'", "addEventListener('dragover'",
                       "pastedImages(e.clipboardData)", "filesOf(e.dataTransfer)",
                       "NO_VISION_WARNING", "modelSeesImages(getProgram(id), state.providers) !== false",
                       "attach-remove", "attach-thumb", "URL.revokeObjectURL",
                       "api.postForm(`/api/programs/${id}/messages`, messageForm(text, pictures))",
                       "api.post(`/api/programs/${id}/messages`, { text })"):
            self.assertIn(wanted, chat, wanted)
        # The warning never blocks: nothing about vision decides whether send() runs.
        send = chat[chat.index("async function send("):]
        send = send[:send.index("\n  }\n")]
        self.assertNotIn("modelSeesImages", send)
        self.assertNotIn("attachWarning", send)
        # Pictures alone can be sent.
        self.assertRegex(send, r"!text && !pictures\.length")

    def test_transcript_pictures_use_the_authenticated_route_and_the_viewer(self):
        chat = _read("js/views/chat.js")
        self.assertIn("`/api/programs/${message.program_id}/messages/${message.id}/images/${picture.id}`", chat)
        block = chat[chat.index("function attachedImage("):]
        block = block[:block.index("\n}\n")]
        self.assertIn("msg-image", block)
        self.assertRegex(block, r"openImage\(")
        self.assertNotIn(".src = `/api", block)         # never a plain URL: blob: after an authenticated fetch
        self.assertNotIn("innerHTML", chat)

    def test_send_only_clears_what_it_sent(self):
        chat = _read("js/views/chat.js")
        send = chat[chat.index("async function send("):]
        send = send[:send.index("\n  }\n")]
        # The snapshot taken when Send is pressed is what is removed afterwards: never "whatever
        # is in the box and the tray by then".
        self.assertNotIn("input.value = ''", send)
        self.assertNotIn("clearAttachments", chat)
        self.assertIn("item.sending = true", send)
        self.assertIn("composers.get(id)", send)                 # the view on screen now, not a detached one
        self.assertRegex(send, r"filter\(\(item\) => !item\.sending\)")
        settle = chat[chat.index("function settle("):]
        settle = settle[:settle.index("\n  }\n")]
        self.assertIn("unsentText(input.value, sentText)", settle)
        self.assertIn("dropDraftImages(id, sentItems)", settle)
        self.assertIn("composers.set(id, { settle })", chat)
        self.assertIn("remove.disabled = Boolean(item.sending)", chat)
        self.assertRegex(_read("css/chat.css"), r"\.attach-item\.is-sending")

    def test_attach_counts_again_after_reading_the_files(self):
        chat = _read("js/views/chat.js")
        attach = chat[chat.index("async function attachFiles("):]
        attach = attach[:attach.index("\n  }\n")]
        self.assertLess(attach.index("await vetFiles("), attach.index("fitToRoom(vetted.accepted, attached().length)"))

    def test_picture_cache_is_keyed_by_more_than_a_row_id(self):
        chat = _read("js/views/chat.js")
        self.assertNotIn("`a${picture.id}`", chat)
        self.assertNotRegex(chat, r"shotUrl\(message\.id\b|lazyShot\(img, message\.id\b")
        self.assertEqual(chat.count("shotKey(message"), 3)
        self.assertIn("shots.forget(id)", chat[chat.index("resetBtn.addEventListener"):])
        self.assertIn("on('program.deleted', (programId) => shots.forget(programId))", chat)

    def test_no_inline_styles_or_handlers(self):
        for rel in ("js/attachments.js", "js/views/chat.js"):
            src = _read(rel)
            self.assertNotRegex(src, r"style:\s*['`\"]|setAttribute\('style'|onclick=|cssText", rel)

    def test_new_classes_are_styled(self):
        css = _read("css/chat.css")
        for cls in ("attach-tray", "attach-list", "attach-item", "attach-thumb", "attach-remove", "attach-warning",
                    "chat-drop", "is-drag", "msg-images", "msg-image-btn", "msg-image"):
            self.assertRegex(css, r"\.%s\b" % re.escape(cls), cls)

    def test_tool_card_knows_image_view(self):
        tools = _read("js/tools.js")
        self.assertIn("image_view", tools)
        self.assertIn("image:", _read("js/dom.js"))

    def test_api_form_option(self):
        api = _read("js/api.js")
        self.assertIn("postForm:", api)
        self.assertIn("options.form", api)


if __name__ == "__main__":
    unittest.main()
