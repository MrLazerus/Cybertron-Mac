"""Program picture in the web UI (SPEC Deviations "Program picture"): avatars.js under Node >= 22
with a minimal fake DOM (skipped otherwise), and static checks of the badge users and the
settings page.

The canvas crop/downscale (squarePicture) needs a real browser: it was checked by hand against
the fake grid; here only its pure part (cropSquare) runs.
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER
from test_web_messages import _node

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);

// --- a DOM just big enough for h() and avatar() ------------------------------------------------
class ClassList {
  constructor(el) { this.el = el; }
  get set() { return new Set(this.el.className.split(/\s+/).filter(Boolean)); }
  add(c) { const s = this.set; s.add(c); this.el.className = [...s].join(' '); }
  remove(c) { const s = this.set; s.delete(c); this.el.className = [...s].join(' '); }
  contains(c) { return this.set.has(c); }
}
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.className = ''; this.children = []; this.attrs = {};
    this.dataset = {}; this.listeners = {}; this.textContent = ''; this.classList = new ClassList(this);
    this.src = ''; this.alt = ''; this.decoding = ''; this.draggable = true; this.hidden = false;
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  append(...kids) { for (const k of kids) this.children.push(k); }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  fire(type) { for (const fn of this.listeners[type] || []) fn({ type }); }
}
globalThis.Node = El;
globalThis.document = { createElement: (tag) => new El(tag) };
globalThis.window = globalThis;

// --- network and object URLs ---------------------------------------------------------------------
const fetched = [];
let failNext = false;
globalThis.fetch = async (url, init) => {
  fetched.push({ url: String(url), init });
  if (failNext) { failNext = false; return new Response('{"error":"gone"}', { status: 404 }); }
  return new Response(new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' }), { status: 200 });
};
const made = [];
const revoked = [];
const realCreate = URL.createObjectURL.bind(URL);
URL.createObjectURL = (blob) => { const u = realCreate(blob); made.push(u); return u; };
URL.revokeObjectURL = (u) => { revoked.push(u); };
const tick = async () => { for (let i = 0; i < 10; i += 1) await new Promise((r) => setTimeout(r, 0)); };

const store = await mod('store.js');
const { avatar, cropSquare, createAvatarCache, avatarPath, avatarTiming } = await mod('avatars.js');
const results = {};
function check(name, cond, detail = '') { results[name] = cond ? true : `FAILED ${detail}`; }
const img = (node) => node.children.find((c) => c.tagName === 'IMG');
const text = (node) => node.children.find((c) => c.className === 'avatar-text');

// --- cropSquare --------------------------------------------------------------------------------
{
  const a = cropSquare(4000, 3000), b = cropSquare(300, 900), c = cropSquare(128, 128), d = cropSquare(0, 10);
  check('crop_landscape', a.sx === 500 && a.sy === 0 && a.side === 3000, JSON.stringify(a));
  check('crop_portrait', b.sx === 0 && b.sy === 300 && b.side === 300, JSON.stringify(b));
  check('crop_square', c.sx === 0 && c.sy === 0 && c.side === 128);
  check('crop_empty', d.side === 0);
}

// --- no picture: initials, no fetch --------------------------------------------------------------
{
  const n = avatar({ id: 1, name: 'Scout Two', color: 'orange', avatar_version: null }, 'sm');
  check('initials', text(n).textContent === 'ST' && n.className === 'avatar c-orange sm', n.className);
  check('no_img_without_picture', !img(n));
  check('unknown_colour_is_cyan', avatar({ id: 1, name: 'x', color: 'pink' }).className.includes('c-cyan'));
  check('no_id_no_img', !img(avatar({ name: 'New', avatar_version: 'abc' })));
  await tick();
  check('nothing_fetched', fetched.length === 0);
}

// --- a picture: loads once, every badge shares the URL -------------------------------------------
{
  const program = { id: 2, name: 'Alpha', color: 'green', avatar_version: 'v1' };
  const first = avatar(program, 'lg');
  check('initials_until_loaded', !first.classList.contains('has-img') && text(first).textContent === 'AL');
  const second = avatar(program, 'sm');
  await tick();
  check('one_fetch_for_two_badges', fetched.length === 1, String(fetched.length));
  check('fetch_url_has_version', fetched[0].url === '/api/programs/2/avatar?v=v1' && avatarPath(2, 'v1') === fetched[0].url);
  check('fetch_may_revalidate', fetched[0].init.cache === 'default');
  check('first_shows_picture', first.classList.contains('has-img') && img(first).src === made[0]);
  check('second_shows_same_url', second.classList.contains('has-img') && img(second).src === made[0]);
  check('img_not_draggable', img(first).draggable === false && img(first).alt === '');
  const third = avatar(program, 'sm');           // a re-render (the grid does this on every update)
  check('rerender_is_synchronous', third.classList.contains('has-img') && img(third).src === made[0]);
  await tick();
  check('rerender_fetches_nothing', fetched.length === 1);
  // A broken image falls back to the initials.
  img(third).fire('error');
  check('error_shows_initials', !third.classList.contains('has-img'));
}

// --- a new version replaces the URL and revokes the old one; removing revokes ------------------
{
  const old = made[0];
  const n = avatar({ id: 2, name: 'Alpha', color: 'green', avatar_version: 'v2' });
  await tick();
  check('new_version_fetched', fetched.length === 2 && fetched[1].url.endsWith('?v=v2'));
  check('old_url_revoked', revoked.includes(old));
  check('new_url_shown', img(n).src === made[1] && !revoked.includes(made[1]));
  avatar({ id: 2, name: 'Alpha', color: 'green', avatar_version: null });
  await tick();
  check('removed_picture_revoked', revoked.includes(made[1]));
}

// --- deleting the program revokes its URL --------------------------------------------------------
{
  avatar({ id: 3, name: 'Beta', avatar_version: 'b1' });
  await tick();
  const url = made[made.length - 1];
  store.applySnapshot({ programs: [{ id: 3, name: 'Beta', avatar_version: 'b1', position: 1 }] });
  store.removeProgram(3);
  await tick();
  check('deleted_program_revoked', revoked.includes(url));
}

// --- a failed load keeps the initials and is not retried on every render -------------------------
{
  const before = fetched.length;
  failNext = true;
  const n = avatar({ id: 4, name: 'Gamma', avatar_version: 'g1' });
  await tick();
  check('failed_keeps_initials', !n.classList.contains('has-img'));
  avatar({ id: 4, name: 'Gamma', avatar_version: 'g1' });
  await tick();
  check('failed_not_refetched_at_once', fetched.length === before + 1, String(fetched.length - before));
}

// --- a badge that stays on the page (the sidebar keeps its rows) retries a failed load itself --
{
  const timers = [];
  let clock = Date.now() + 10 * 60 * 1000;
  avatarTiming.now = () => clock;
  avatarTiming.later = (fn, ms) => timers.push({ fn, ms });
  failNext = true;
  const kept = avatar({ id: 6, name: 'Delta', avatar_version: 'd1' });
  await tick();
  check('retry_scheduled', !kept.classList.contains('has-img') && timers.length === 1 && timers[0].ms > 60000,
    `${timers.length} ${timers[0] && timers[0].ms}`);
  clock += 61 * 1000;
  timers.shift().fn();
  await tick();
  check('kept_badge_recovers', kept.classList.contains('has-img') && timers.length === 0);
  // a badge no longer on the page, or for an older picture, stops asking
  failNext = true;
  const gone = avatar({ id: 8, name: 'Echo', avatar_version: 'e1' });
  await tick();
  gone.isConnected = false;
  clock += 61 * 1000;
  let before = fetched.length;
  timers.shift().fn();
  await tick();
  check('detached_badge_stops', fetched.length === before && timers.length === 0);
  failNext = true;
  avatar({ id: 9, name: 'Fox', avatar_version: 'f1' });
  await tick();
  avatar({ id: 9, name: 'Fox', avatar_version: null });     // picture removed meanwhile
  clock += 61 * 1000;
  before = fetched.length;
  timers.shift().fn();
  await tick();
  check('old_version_stops', fetched.length === before);
  avatarTiming.later = (fn, ms) => setTimeout(fn, ms);
}

// --- the cache on its own: retry after a minute, late results of a replaced load are freed -------
{
  let clock = 1000;
  const loads = [];
  const freed = [];
  const cache = createAvatarCache((id, v) => new Promise((resolve, reject) => loads.push({ id, v, resolve, reject })),
    (u) => freed.push(u), () => clock);
  const a = cache.get(7, 'x');
  await tick();
  loads[0].reject(new Error('down'));
  await a.catch(() => {});
  await tick();
  cache.get(7, 'x');
  await tick();
  check('no_retry_within_a_minute', loads.length === 1);
  clock += 61 * 1000;
  cache.get(7, 'x');
  await tick();
  check('retry_after_a_minute', loads.length === 2);
  cache.get(7, 'y');                         // replaced while the load for 'x' still runs
  await tick();
  loads[1].resolve('blob:x');
  await tick();
  check('late_result_freed', freed.includes('blob:x') && cache.peek(7, 'x') === null);
  loads[2].resolve('blob:y');
  await tick();
  check('current_result_kept', cache.peek(7, 'y') === 'blob:y' && cache.size === 1);
  cache.forget(7);
  await tick();
  check('forget_frees', freed.includes('blob:y') && cache.size === 0);
}

console.log(JSON.stringify(results));
process.exit(0);
"""


def js(name: str) -> str:
    return (WEB / "js" / name).read_text(encoding="utf-8")


class AvatarModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if not node:
            raise unittest.SkipTest("needs Node >= 22 on the dev machine")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS,
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f"harness crashed:\n{proc.stdout}\n{proc.stderr}")
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_every_check_passed(self):
        self.assertGreaterEqual(len(self.results), 30)
        failed = {k: v for k, v in self.results.items() if v is not True}
        self.assertEqual(failed, {})


class AvatarStaticTests(unittest.TestCase):
    def test_every_badge_comes_from_avatars_js(self):
        self.assertNotIn("export function avatar", js("dom.js"))
        users = []
        for path in sorted((WEB / "js").rglob("*.js")):
            src = path.read_text(encoding="utf-8")
            if re.search(r"\bavatar\(", src) and path.name != "avatars.js":
                users.append(path.relative_to(WEB / "js").as_posix())
                self.assertRegex(src, r"import \{[^}]*\bavatar\b[^}]*\} from '\.\.?/avatars\.js';", path.name)
        for needed in ("views/sidebar.js", "views/grid.js", "views/program.js", "views/chat.js", "approvals.js",
                       "views/programsettings.js"):
            self.assertIn(needed, users)

    def test_sidebar_and_chat_follow_a_new_picture(self):
        self.assertIn("program.avatar_version || ''", js("views/sidebar.js"))
        chat = js("views/chat.js")
        self.assertIn("querySelectorAll('.msg-who > .avatar')", chat)
        # the empty-conversation card is redrawn too
        handler = chat[chat.index("subs.on('program', (program) => {"):]
        handler = handler[:handler.index("\n  });")]
        self.assertIn("overlay.classList.contains('is-empty')) setOverlay('empty')", handler)

    def test_badges_retry_a_failed_picture_themselves(self):
        src = js("avatars.js")
        self.assertIn("avatarTiming.later(", src)
        self.assertIn("node.isConnected !== false && wanted.get(id) === version", src)

    def test_settings_upload_and_remove(self):
        src = js("views/programsettings.js")
        self.assertIn("squarePicture(file)", src)
        self.assertIn("uploadAvatar(id,", src)
        self.assertIn("api.del(`/api/programs/${id}/avatar`)", src)
        self.assertIn("picRemoveBtn.hidden = !now.avatar_version", src)
        av = js("avatars.js")
        self.assertIn("method: 'PUT'", av)
        self.assertIn("canvas.toBlob", av)
        self.assertIn("AVATAR_SIZE = 128", av)
        self.assertIn("AVATAR_MAX_BYTES = 200 * 1024", av)

    def test_client_limits_are_the_servers(self):
        from cybertron import programs
        self.assertEqual(programs.AVATAR_MAX_BYTES, 200 * 1024)
        self.assertEqual(programs.AVATAR_MAX_SIDE, 512)

    def test_styles_and_no_inline_styles(self):
        css = (WEB / "css" / "tron.css").read_text(encoding="utf-8")
        for rule in (".avatar-img", ".avatar.has-img .avatar-img", ".avatar.has-img .avatar-text"):
            self.assertIn(rule, css)
        app = (WEB / "css" / "app.css").read_text(encoding="utf-8")
        for rule in (".picture-row", ".picture-preview", ".picture-actions", ".picture-buttons"):
            self.assertIn(rule, app)
        for name in ("avatars.js", "views/programsettings.js"):
            self.assertIsNone(re.search(r"\.style\.|style:|innerHTML", js(name)), name)


if __name__ == "__main__":
    unittest.main()
