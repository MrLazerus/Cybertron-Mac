"""CDP browser tools against a real local Chrome/Chromium (headless). Skipped when no
browser is installed. Set CYBERTRON_TEST_BROWSER to point at a specific binary."""

import asyncio
import os
import shutil
import socket
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ("common", "programd"):
    p = os.path.join(ROOT, sub)
    if p not in sys.path:
        sys.path.insert(0, p)

from aiohttp import web  # noqa: E402

from cybertron_programd.browser import normalize_url, parse_key  # noqa: E402
from cybertron_programd.config import Config  # noqa: E402
from cybertron_programd.result import ToolError  # noqa: E402
from cybertron_programd.tools import ToolRunner  # noqa: E402


def find_test_browser():
    candidates = [
        os.environ.get("CYBERTRON_TEST_BROWSER", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome-stable") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    for c in candidates:
        if c and os.access(c, os.X_OK):
            return c
    return None


BROWSER = find_test_browser()

PAGE = """<!doctype html><html><head><title>Test Page</title>
<style>.card{cursor:pointer;padding:8px} .vh{position:absolute;opacity:0;width:0;height:0}</style></head>
<body>
<h1>Welcome to the test page</h1>
<a href="/two" id="l1">Go to page two</a>
<a href="/two" target="_blank" id="l2">Open in new tab</a>
<button id="b1">Press me</button>
<button id="b2" disabled>Cannot press</button>
<button id="alert">Show alert</button>
<label for="email">Email address</label><input id="email" type="email" value="old@example.com">
<input id="pw" type="password" placeholder="Password">
<textarea id="ta" aria-label="Comment"></textarea>
<select id="sel" name="colour"><option value="r">Red</option><option value="g">Green</option><option value="b">Blue</option></select>
<input type="checkbox" id="cb" class="vh"><label for="cb" id="cblabel">Accept terms</label>
<div class="card" id="card">Clickable card</div>
<div id="host"></div>
<div id="ce" contenteditable="true" aria-label="Rich editor">start</div>
<input type="date" id="date" aria-label="Start date">
<form action="/two" method="get"><input name="q" id="q" placeholder="Search"></form>
<iframe src="/frame" width="300" height="80"></iframe>
<p id="out">nothing yet</p>
<div style="height:3000px">spacer</div>
<p id="bottom">The very bottom</p>
<script>
  const out = document.getElementById('out');
  document.getElementById('b1').addEventListener('click', (e) => { out.textContent = 'pressed trusted=' + e.isTrusted; });
  document.getElementById('alert').addEventListener('click', () => { alert('hello from alert'); out.textContent = 'alert done'; });
  document.getElementById('card').addEventListener('click', () => { out.textContent = 'card clicked'; });
  const root = document.getElementById('host').attachShadow({mode: 'open'});
  const sb = document.createElement('button'); sb.textContent = 'Shadow button';
  sb.addEventListener('click', () => { out.textContent = 'shadow clicked'; });
  root.appendChild(sb);
  document.getElementById('ta').addEventListener('keydown', (e) => { if (e.key === 'Enter') window.lastKey = 'Enter'; });
  setTimeout(() => { const p = document.createElement('p'); p.textContent = 'late arrival'; document.body.insertBefore(p, out); }, 1200);
</script>
</body></html>"""

PAGE_TWO = """<!doctype html><html><head><title>Page Two</title></head>
<body><h1>Second page</h1><p id="q"></p><a href="/">Back home</a>
<script>document.getElementById('q').textContent = 'query=' + new URLSearchParams(location.search).get('q');</script>
</body></html>"""

UPLOAD = """<!doctype html><html><head><title>Upload</title></head><body>
<button id="pick">Choose a document</button>
<input type="file" id="hidden" style="display:none">
<input type="file" id="plain" aria-label="Plain upload">
<p id="out">no file</p>
<script>
  const out = document.getElementById('out');
  document.getElementById('pick').addEventListener('click', () => document.getElementById('hidden').click());
  for (const id of ['hidden', 'plain'])
    document.getElementById(id).addEventListener('change', (e) => { out.textContent = id + ' got ' + e.target.files[0].name; });
</script></body></html>"""

FRAME = """<!doctype html><html><body><button id="fb" onclick="parent.document.getElementById('out').textContent='frame clicked'">Frame button</button><p>inside the frame</p></body></html>"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PureTests(unittest.TestCase):
    def test_normalize_url(self):
        self.assertEqual(normalize_url("example.com"), "https://example.com")
        self.assertEqual(normalize_url("example.com:8080/x"), "https://example.com:8080/x")
        self.assertEqual(normalize_url("localhost:3000"), "http://localhost:3000")
        self.assertEqual(normalize_url("127.0.0.1:8000/a"), "http://127.0.0.1:8000/a")
        self.assertEqual(normalize_url("http://x.test/a"), "http://x.test/a")
        self.assertEqual(normalize_url("about:blank"), "about:blank")
        self.assertEqual(normalize_url("/tmp/a.html"), "file:///tmp/a.html")
        with self.assertRaises(ToolError):
            normalize_url("javascript:alert(1)")
        with self.assertRaises(ToolError):
            normalize_url("  ")

    def test_parse_key(self):
        k = parse_key("Enter")
        self.assertEqual((k["key"], k["windowsVirtualKeyCode"], k["text"]), ("Enter", 13, "\r"))
        k = parse_key("Control+a")
        self.assertEqual((k["key"], k["code"], k["modifiers"]), ("a", "KeyA", 2))
        self.assertNotIn("text", k)
        k = parse_key("Shift+Tab")
        self.assertEqual((k["key"], k["modifiers"]), ("Tab", 8))
        k = parse_key("ctrl+shift+T")
        self.assertEqual((k["key"], k["modifiers"]), ("T", 10))
        self.assertEqual(parse_key("x")["text"], "x")
        self.assertEqual(parse_key("PageDown")["windowsVirtualKeyCode"], 34)
        self.assertEqual(parse_key("F5")["windowsVirtualKeyCode"], 116)
        for bad in ("", "Hyper+a", "NotAKey", "Control+"):
            with self.assertRaises(ToolError, msg=bad):
                parse_key(bad)


@unittest.skipUnless(BROWSER, "no Chrome/Chromium available")
class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        home = self.base / "home"
        home.mkdir()
        self.cfg = Config(slug="testprogram", home=Path(os.path.realpath(home)), socket_path=self.base / "b.sock",
                          display="", cdp_port=free_port(), geometry="1280x800",
                          env_file=self.base / "none.env", browser_file=self.base / "none",
                          browser_override=BROWSER, headless=True,
                          browser_args=["--no-proxy-server"],
                          allow_no_sandbox_file=self.base / "allow-no-sandbox")
        self.cfg.ensure_dirs()
        self.runner = ToolRunner(self.cfg)
        app = web.Application()

        def page(body, status=200):
            async def handler(_request):
                return web.Response(text=body, status=status, content_type="text/html")
            return handler

        app.router.add_get("/", page(PAGE))
        app.router.add_get("/two", page(PAGE_TWO))
        app.router.add_get("/frame", page(FRAME))
        app.router.add_get("/upload", page(UPLOAD))
        app.router.add_get("/missing", page("<h1>gone</h1>", 404))
        self.web_runner = web.AppRunner(app)
        await self.web_runner.setup()
        port = free_port()
        await web.TCPSite(self.web_runner, "127.0.0.1", port).start()
        self.url = f"http://127.0.0.1:{port}"

    async def asyncTearDown(self):
        proc = self.runner.browser.proc
        await self.runner.close()
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                proc.kill()
        await self.web_runner.cleanup()
        await asyncio.sleep(0.3)
        shutil.rmtree(self.base, ignore_errors=True)

    async def tool(self, name, **args):
        r = await self.runner.run("c", name, args)
        return r

    def ref(self, snapshot_text, needle):
        """ref number of the first element line containing needle"""
        for line in snapshot_text.splitlines():
            if line.startswith("[") and needle in line:
                return int(line[1:line.index("]")])
        self.fail(f"no element line containing {needle!r} in:\n{snapshot_text}")

    async def out(self):
        r = await self.tool("browser_eval", js="document.getElementById('out').textContent")
        return r.text

    async def test_full_flow(self):
        # ---- navigate + snapshot content ----------------------------------------------------
        r = await self.tool("browser_navigate", url=self.url + "/")
        self.assertTrue(r.ok, r.text)
        s = r.text
        self.assertIn(f"URL: {self.url}/", s)
        self.assertIn("Title: Test Page", s)
        self.assertIn('link "Go to page two" -> /two', s)
        self.assertIn('button "Press me"', s)
        self.assertRegex(s, r'button "Cannot press" \(.*disabled')
        self.assertRegex(s, r'textbox\(email\) "Email address" value="old@example.com"')
        self.assertRegex(s, r'textbox\(password\) "Password"')
        self.assertIn('textbox "Comment"', s)
        self.assertRegex(s, r'combobox "colour" value="Red" options: Red \| Green \| Blue')
        self.assertIn('checkbox "Accept terms"', s)
        self.assertIn('clickable "Clickable card"', s)
        self.assertIn('button "Shadow button"', s)
        self.assertIn('button "Frame button"', s)
        self.assertIn("Welcome to the test page", s)
        self.assertIn("inside the frame", s)
        self.assertIn("opens new tab", s)
        health = await self.runner.browser.status()
        self.assertEqual(health, "up")

        # ---- click: real (trusted) mouse event ----------------------------------------------
        r = await self.tool("browser_click", ref=self.ref(s, 'button "Press me"'))
        self.assertTrue(r.ok, r.text)
        self.assertIn("pressed trusted=true", r.text)
        s = r.text
        r = await self.tool("browser_click", ref=self.ref(s, "Clickable card"))
        self.assertIn("card clicked", r.text)
        r = await self.tool("browser_click", ref=self.ref(r.text, "Shadow button"))
        self.assertIn("shadow clicked", r.text)
        r = await self.tool("browser_click", ref=self.ref(r.text, "Frame button"))
        self.assertIn("frame clicked", r.text)
        # hidden checkbox operated through its label
        r = await self.tool("browser_click", ref=self.ref(r.text, "Accept terms"))
        self.assertRegex(r.text, r'checkbox "Accept terms" \(.*checked')
        s = r.text

        # ---- stale / bad refs ---------------------------------------------------------------
        bad = await self.tool("browser_click", ref=9999)
        self.assertFalse(bad.ok)
        self.assertIn("No element with ref 9999", bad.text)

        # ---- dialogs are auto-accepted and reported --------------------------------------------
        r = await self.tool("browser_click", ref=self.ref(s, "Show alert"))
        self.assertTrue(r.ok, r.text)
        self.assertIn("alert dialog appeared and was accepted", r.text)
        self.assertIn("hello from alert", r.text)
        self.assertIn("alert done", r.text)
        s = r.text

        # ---- typing ---------------------------------------------------------------------------
        r = await self.tool("browser_type", ref=self.ref(s, "Email address"), text="new@example.com")
        self.assertTrue(r.ok, r.text)
        self.assertIn('value="new@example.com"', r.text)
        self.assertNotIn("old@example.com", r.text)
        r = await self.tool("browser_type", ref=self.ref(r.text, '"Password"'), text="hunter2")
        self.assertNotIn("hunter2", r.text)
        self.assertIn("•••", r.text)
        r = await self.tool("browser_type", ref=self.ref(r.text, '"Comment"'), text="line one\nline two")
        v = await self.tool("browser_eval", js="document.getElementById('ta').value")
        self.assertEqual(v.text, '"line one\\nline two"')
        r = await self.tool("browser_type", ref=self.ref(r.text, '"Comment"'), text="")
        v = await self.tool("browser_eval", js="document.getElementById('ta').value")
        self.assertEqual(v.text, '""')
        r = await self.tool("browser_type", ref=self.ref(r.text, "combobox"), text="Green")
        self.assertIn('value="Green"', r.text)
        bad = await self.tool("browser_type", ref=self.ref(r.text, "combobox"), text="Purple")
        self.assertFalse(bad.ok)
        self.assertIn("Red | Green | Blue", bad.text)
        r = await self.tool("browser_snapshot")
        r = await self.tool("browser_type", ref=self.ref(r.text, "Rich editor"), text="edited text")
        v = await self.tool("browser_eval", js="document.getElementById('ce').innerText")
        self.assertEqual(v.text, '"edited text"')
        r = await self.tool("browser_type", ref=self.ref(r.text, "Start date"), text="2025-03-09")
        v = await self.tool("browser_eval", js="document.getElementById('date').value")
        self.assertEqual(v.text, '"2025-03-09"')
        bad = await self.tool("browser_type", ref=self.ref(r.text, "Accept terms"), text="x")
        self.assertFalse(bad.ok)

        # ---- press ------------------------------------------------------------------------------
        r = await self.tool("browser_snapshot")
        await self.tool("browser_type", ref=self.ref(r.text, '"Comment"'), text="abc")
        r = await self.tool("browser_press", key="Enter")
        self.assertTrue(r.ok, r.text)
        v = await self.tool("browser_eval", js="[window.lastKey, document.getElementById('ta').value]")
        self.assertEqual(v.text.replace("\n", "").replace(" ", ""), '["Enter","abc\\n"]')
        await self.tool("browser_press", key="Control+a")
        await self.tool("browser_press", key="Backspace")
        v = await self.tool("browser_eval", js="document.getElementById('ta').value")
        self.assertEqual(v.text, '""')

        # ---- eval ---------------------------------------------------------------------------------
        v = await self.tool("browser_eval", js="({a: 1, b: [true, null]})")
        self.assertEqual(v.text.replace("\n", "").replace(" ", ""), '{"a":1,"b":[true,null]}')
        v = await self.tool("browser_eval", js="await new Promise(r => setTimeout(() => r(42), 50))")
        self.assertEqual(v.text, "42")
        v = await self.tool("browser_eval", js="const n = 2; return n * 21;")
        self.assertEqual(v.text, "42")
        v = await self.tool("browser_eval", js="nonexistentFunction()")
        self.assertFalse(v.ok)
        self.assertIn("nonexistentFunction", v.text)
        v = await self.tool("browser_eval", js="console.log(1)")
        self.assertEqual(v.text, "undefined")

        # ---- wait ---------------------------------------------------------------------------------
        r = await self.tool("browser_wait", text="LATE ARRIVAL", seconds=5)
        self.assertTrue(r.meta["found"], r.text)
        r = await self.tool("browser_wait", text="never there", seconds=1)
        self.assertFalse(r.meta["found"])
        self.assertIn("did NOT appear", r.text)
        r = await self.tool("browser_wait", seconds=0.2)
        self.assertIn("waited 0.2 s", r.text)

        # ---- scroll -------------------------------------------------------------------------------
        r = await self.tool("browser_scroll", direction="down", amount=600)
        self.assertTrue(r.ok, r.text)
        y = await self.tool("browser_eval", js="window.scrollY")
        self.assertGreater(int(y.text), 300)
        self.assertRegex(r.text, r"Scroll: \d+ of \d+ px")
        r = await self.tool("browser_scroll", direction="up", amount=5000)
        y = await self.tool("browser_eval", js="window.scrollY")
        self.assertEqual(int(y.text), 0)
        # an off-screen element is scrolled into view before the click
        await self.tool("browser_eval", js="document.getElementById('bottom').setAttribute('onclick', \"document.getElementById('out').textContent = 'bottom clicked'\")")
        r = await self.tool("browser_snapshot")
        r = await self.tool("browser_click", ref=self.ref(r.text, "The very bottom"))
        self.assertIn("bottom clicked", await self.out())
        await self.tool("browser_scroll", direction="up", amount=20000)

        # ---- submit + navigation + back -----------------------------------------------------------
        r = await self.tool("browser_snapshot")
        r = await self.tool("browser_type", ref=self.ref(r.text, '"Search"'), text="tron grid", submit=True)
        self.assertTrue(r.ok, r.text)
        self.assertIn("Title: Page Two", r.text)
        self.assertIn("query=tron grid", r.text)
        r = await self.tool("browser_back")
        self.assertIn("Title: Test Page", r.text)
        r = await self.tool("browser_click", ref=self.ref(r.text, "Go to page two"))
        self.assertIn("Title: Page Two", r.text)
        self.assertIn("Second page", r.text)
        r = await self.tool("browser_back")
        self.assertIn("Title: Test Page", r.text)

        # ---- new tab opened by a click -------------------------------------------------------------
        r = await self.tool("browser_click", ref=self.ref(r.text, "Open in new tab"))
        self.assertTrue(r.ok, r.text)
        self.assertIn("opened a new tab; switched to it", r.text)
        self.assertIn("Title: Page Two", r.text)
        self.assertIn("Tabs (* = current):", r.text)
        r = await self.tool("browser_tabs", action="list")
        lines = [ln for ln in r.text.splitlines() if "[" in ln]
        self.assertEqual(len(lines), 2, r.text)
        self.assertTrue(lines[1].startswith("*[1]"), r.text)
        r = await self.tool("browser_tabs", action="select", index=0)
        self.assertIn("Title: Test Page", r.text)
        r = await self.tool("browser_tabs", action="new", url=self.url + "/two?q=tab3")
        self.assertIn("query=tab3", r.text)
        r = await self.tool("browser_tabs", action="close")
        self.assertEqual(r.meta["count"], 2)
        r = await self.tool("browser_tabs", action="close", index=1)
        self.assertEqual(r.meta["count"], 1)
        r = await self.tool("browser_tabs", action="close")          # last tab: replaced, browser stays
        self.assertEqual(r.meta["count"], 1)
        self.assertTrue(self.runner.browser.conn.alive)
        bad = await self.tool("browser_tabs", action="select", index=7)
        self.assertFalse(bad.ok)

        # ---- errors -----------------------------------------------------------------------------
        r = await self.tool("browser_navigate", url=self.url + "/missing")
        self.assertIn("HTTP status: 404", r.text)
        bad = await self.tool("browser_navigate", url="http://127.0.0.1:1/")
        self.assertFalse(bad.ok)
        self.assertIn("Could not load", bad.text)

    async def test_relaunch_after_browser_dies(self):
        r = await self.tool("browser_navigate", url=self.url + "/two?q=first")
        self.assertTrue(r.ok, r.text)
        first = self.runner.browser.proc
        first.kill()
        await first.wait()
        await asyncio.sleep(0.5)
        self.assertEqual(await self.runner.browser.status(), "down")
        r = await self.tool("browser_snapshot")
        self.assertTrue(r.ok, r.text)
        self.assertIn("has been restarted", r.text)
        self.assertIsNot(self.runner.browser.proc, first)
        r = await self.tool("browser_navigate", url=self.url + "/two?q=again")
        self.assertIn("query=again", r.text)

    async def test_file_chooser_is_intercepted(self):
        doc = self.cfg.home / "report.txt"
        doc.write_text("hello")
        r = await self.tool("browser_navigate", url=self.url + "/upload")
        self.assertEqual(r.meta.get("browser_sandbox"), "on")
        button = self.ref(r.text, "Choose a document")
        # a JS-triggered chooser on a hidden input: no native dialog, a note instead
        r = await self.tool("browser_click", ref=button)
        self.assertTrue(r.ok, r.text)
        self.assertIn("file chooser", r.text)
        self.assertIn("browser_type", r.text)
        tab = self.runner.browser.tabs[self.runner.browser.current]
        self.assertIsNotNone(tab.chooser)
        r = await self.tool("browser_type", ref=button, text="/definitely/not/here.txt")
        self.assertFalse(r.ok)
        self.assertIn("waiting for a file", r.text)
        r = await self.tool("browser_type", ref=button, text=f"{doc}\n{doc}")
        self.assertFalse(r.ok)
        self.assertIn("single file", r.text)
        r = await self.tool("browser_type", ref=button, text=str(doc))
        self.assertTrue(r.ok, r.text)
        self.assertIn("attached 1 file", r.text)
        self.assertIn("hidden got report.txt", r.text)
        self.assertIsNone(tab.chooser)
        # clicking a visible file input directly is intercepted the same way...
        plain = self.ref(r.text, "Plain upload")
        r = await self.tool("browser_click", ref=plain)
        self.assertIn("file chooser", r.text)
        # ...and another click dismisses the unanswered chooser
        r = await self.tool("browser_click", ref=self.ref(r.text, "Plain upload"))
        r = await self.tool("browser_snapshot")
        tab = self.runner.browser.tabs[self.runner.browser.current]
        r = await self.tool("browser_type", ref=plain, text=str(doc))
        self.assertIn("plain got report.txt", r.text)
        self.assertIsNone(tab.chooser)
        # interception is off again between programd's own actions (a human gets the real dialog)
        sent = []
        real_send = self.runner.browser.conn.send

        async def spy(method, params=None, *a, **kw):
            sent.append((method, params))
            return await real_send(method, params, *a, **kw)
        self.runner.browser.conn.send = spy
        await self.tool("browser_click", ref=self.ref(r.text, "Choose a document"))
        toggles = [p["enabled"] for m, p in sent if m == "Page.setInterceptFileChooserDialog"]
        self.assertEqual(toggles, [True, False])

    async def test_cancel_frees_the_browser(self):
        r = await self.tool("browser_navigate", url=self.url + "/two?q=c")
        self.assertTrue(r.ok, r.text)
        task = asyncio.create_task(self.runner.run("waiting", "browser_wait", {"seconds": 25}))
        await asyncio.sleep(0.5)
        self.assertTrue(self.runner.browser.lock.locked())
        self.assertTrue(await self.runner.cancel("waiting"))
        r = await asyncio.wait_for(task, 5)
        self.assertFalse(r.ok)
        self.assertTrue(r.meta.get("cancelled"))
        self.assertFalse(self.runner.browser.lock.locked())
        r = await asyncio.wait_for(self.tool("browser_snapshot"), 10)
        self.assertTrue(r.ok, r.text)
        self.assertIn("query=c", r.text)

    async def test_no_sandbox_needs_opt_in_and_is_reported(self):
        self.cfg.browser_args = ["--no-proxy-server", "--no-sandbox"]
        r = await self.tool("browser_navigate", url=self.url + "/two?q=s")
        self.assertTrue(r.ok, r.text)
        self.assertEqual(self.runner.browser.sandbox, "on")       # flag dropped: no opt-in file
        self.assertNotIn("SECURITY", r.text)
        proc = self.runner.browser.proc
        proc.kill()
        await proc.wait()
        await asyncio.sleep(0.5)
        self.cfg.allow_no_sandbox_file.write_text("")
        r = await self.tool("browser_navigate", url=self.url + "/two?q=s2")
        self.assertTrue(r.ok, r.text)
        self.assertIn("WITHOUT its sandbox", r.text)              # first result after the launch
        self.assertEqual(r.meta.get("browser_sandbox"), "off")
        self.assertEqual(self.runner.browser.sandbox_status(), "off")
        self.assertIn("without its sandbox", self.runner.browser.problem)
        r = await self.tool("browser_snapshot")
        self.assertNotIn("WITHOUT its sandbox", r.text)           # said once per launch

    async def test_reattach_to_running_browser(self):
        r = await self.tool("browser_navigate", url=self.url + "/two?q=keep")
        self.assertTrue(r.ok, r.text)
        proc = self.runner.browser.proc
        # a second programd instance (e.g. after a daemon restart) finds the browser on the CDP port
        other = ToolRunner(self.cfg)
        try:
            self.assertEqual(await other.browser.status(), "up")
            r = await other.run("c", "browser_snapshot", {})
            self.assertTrue(r.ok, r.text)
            self.assertIn("query=keep", r.text)
            self.assertIsNone(other.browser.proc)
        finally:
            await other.close()
        self.assertIsNone(proc.returncode)


if __name__ == "__main__":
    unittest.main()
