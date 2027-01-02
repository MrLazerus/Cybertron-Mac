"""Static checks for the web UI (SPEC §5, §0).

The UI ships without a build step and runs under ``Content-Security-Policy: default-src 'self'``,
so these tests guard the things a bundler/linter would normally catch:

* no inline scripts, styles or event-handler attributes in the HTML;
* every asset and every ES-module import resolves to a file in ``web/``;
* no HTML-string sinks (innerHTML & friends), no eval, no CDN/external URLs loaded;
* every ``/api/...`` path the UI calls exists in the contract (SPEC §4.3);
* the Tron design tokens match the contract and reduced motion is honoured;
* class names used from JavaScript exist in the stylesheets.
"""

from __future__ import annotations

import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
JS_FILES = sorted((WEB / "js").rglob("*.js"))
CSS_FILES = sorted((WEB / "css").glob("*.css"))
HTML_FILES = [WEB / "index.html", WEB / "login.html"]

# Paths served by the control server that are not files under web/.
SERVER_PREFIXES = ("/api/", "/novnc/")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def strip_js_comments(src: str) -> str:
    """Remove // and /* */ comments while leaving string/template literals intact."""
    out = []
    i, n = 0, len(src)
    quote = None
    while i < n:
        ch = src[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"`":
            quote = ch
            out.append(ch)
            i += 1
        elif src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j == -1 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            i = n if j == -1 else j + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict]] = []
        self.inline_script_text: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        self._in_script = tag == "script"

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script and data.strip():
            self.inline_script_text.append(data)


def parse_html(path: Path) -> _Collector:
    parser = _Collector()
    parser.feed(read(path))
    return parser


class HtmlTests(unittest.TestCase):
    def test_files_exist(self):
        for path in HTML_FILES:
            self.assertTrue(path.is_file(), f"missing {path}")
        self.assertTrue((WEB / "css" / "tron.css").is_file())

    def test_no_inline_script_style_or_handlers(self):
        for path in HTML_FILES:
            doc = parse_html(path)
            self.assertEqual(doc.inline_script_text, [], f"{path.name}: inline <script> body")
            for tag, attrs in doc.tags:
                self.assertNotEqual(tag, "style", f"{path.name}: <style> element")
                self.assertNotIn("style", attrs, f"{path.name}: style attribute on <{tag}>")
                for name in attrs:
                    self.assertFalse(name.startswith("on"), f"{path.name}: {name} handler on <{tag}>")
                if tag == "script":
                    self.assertIn("src", attrs, f"{path.name}: <script> without src")
                    self.assertEqual(attrs.get("type"), "module", f"{path.name}: scripts must be ES modules")

    def test_assets_are_local_and_exist(self):
        for path in HTML_FILES:
            for tag, attrs in parse_html(path).tags:
                for key in ("src", "href"):
                    url = attrs.get(key)
                    if not url or url.startswith("#"):
                        continue
                    self.assertFalse(re.match(r"^(https?:)?//", url), f"{path.name}: external URL {url}")
                    self.assertTrue(url.startswith("/"), f"{path.name}: {url} must be root-absolute "
                                    "(login.html is served for / and /login.html alike)")
                    if url.startswith(SERVER_PREFIXES):
                        continue
                    target = WEB / url.lstrip("/").split("?")[0].split("#")[0]
                    self.assertTrue(target.is_file(), f"{path.name}: {url} does not exist")

    def test_documents_are_accessible_shells(self):
        for path in HTML_FILES:
            text = read(path)
            self.assertRegex(text, r'<html lang="[a-z-]+">', path.name)
            self.assertIn('<meta name="viewport"', text, path.name)
            self.assertRegex(text, r"<title>[^<]+</title>", path.name)
        index = read(WEB / "index.html")
        for element_id in ("app", "sidebar", "centre", "computer", "btn-kill", "btn-grid",
                           "btn-settings", "btn-approvals", "grid-status-text", "conn-light", "toasts"):
            self.assertIn(f'id="{element_id}"', index, f"index.html lacks #{element_id}")
        login = read(WEB / "login.html")
        for element_id in ("login-form", "setup-form", "login-password", "setup-token",
                           "setup-password", "setup-password2", "login-error", "setup-error",
                           "login-loading", "loading-text", "login-retry", "login-panel"):
            self.assertIn(f'id="{element_id}"', login, f"login.html lacks #{element_id}")

    def test_kill_cannot_be_pushed_out_of_the_topbar(self):
        """Everything else in the bar is in a part that gives way; Kill is outside it and never shrinks."""
        header = re.search(r'<header[^>]*class="topbar.*?</header>', read(WEB / "index.html"), re.S).group(0)
        main = header.index('class="topbar-main"')
        self.assertLess(main, header.index('id="btn-teams"'))
        depth, at = 0, header.rindex("<", 0, main)
        for tag in re.finditer(r"<(/?)div\b", header[at:]):
            depth += -1 if tag.group(1) else 1
            if not depth:
                break
        self.assertGreater(header.index('id="btn-kill"'), at + tag.start())
        self.assertEqual(header.count('id="btn-kill"'), 1)
        css = read(WEB / "css" / "app.css")
        self.assertRegex(css, r"\.topbar-main\s*\{[^}]*min-width:\s*0")

    def test_ids_used_by_scripts_exist(self):
        index_ids = {a["id"] for _, a in parse_html(WEB / "index.html").tags if "id" in a}
        login_ids = {a["id"] for _, a in parse_html(WEB / "login.html").tags if "id" in a}
        for script, ids in (("app.js", index_ids), ("login.js", login_ids)):
            src = strip_js_comments(read(WEB / "js" / script))
            for wanted in re.findall(r"\$\('#([A-Za-z0-9_-]+)'\)", src):
                self.assertIn(wanted, ids, f"{script} looks up #{wanted}, which its page does not define")


IMPORT_RE = re.compile(r"""(?:^|[\s;])(?:import|export)\s+(?:[^'"`;]*?\s+from\s+)?['"]([^'"]+)['"]""", re.M)
DYNAMIC_IMPORT_RE = re.compile(r"""\bimport\(\s*([^)]+?)\s*\)""")


class ModuleTests(unittest.TestCase):
    def test_expected_modules_present(self):
        names = {p.relative_to(WEB / "js").as_posix() for p in JS_FILES}
        for wanted in ("app.js", "api.js", "events.js", "store.js", "dom.js", "markdown.js", "modal.js",
                       "wizard.js", "login.js", "desktop.js", "views/sidebar.js", "views/chat.js",
                       "views/brain.js", "views/resources.js", "views/routines.js", "views/files.js",
                       "views/settings.js", "views/grid.js", "resource-model.js", "speech.js", "speech-model.js",
                       "update-texts.js", "views/updates.js", "info.js", "storage-texts.js", "views/storage.js",
                       "teams-model.js", "views/teams.js", "views/teams-org.js",
                       "views/teams-links.js", "views/teams-messages.js", "views/teams-needs.js",
                       "feature-toggle.js", "switch-texts.js", "gpu-texts.js", "views/gpu.js",
                       "views/code.js", "code-model.js", "code-view.js", "code-files.js", "code-dialogs.js",
                       "code-editor.js", "code-syntax.js", "code-switch.js",
                       "templates-model.js", "views/teams-gallery.js", "views/teams-gallery-parts.js",
                       "views/teams-gallery-detail.js", "views/teams-gallery-setup.js", "views/teams-gallery-text.js",
                       "views/teams-gallery-trial.js", "views/teams-instructions.js"):
            self.assertIn(wanted, names)

    def test_static_imports_resolve(self):
        for path in JS_FILES:
            src = strip_js_comments(read(path))
            for spec in IMPORT_RE.findall(src):
                self.assertTrue(spec.startswith(("./", "../")),
                                f"{path.name}: import '{spec}' must be a relative module path")
                target = (path.parent / spec).resolve()
                self.assertTrue(target.is_file(), f"{path.name}: import '{spec}' does not resolve")
                self.assertTrue(str(target).startswith(str(WEB.resolve())), f"{path.name}: import escapes web/")

    def test_imported_names_are_exported(self):
        export_re = re.compile(
            r"export\s+(?:async\s+)?(?:function\*?|const|let|class)\s+([A-Za-z_$][\w$]*)")
        named_re = re.compile(r"import\s*\{([^}]*)\}\s*from\s*['\"]([^'\"]+)['\"]")
        exports = {p: set(export_re.findall(strip_js_comments(read(p)))) for p in JS_FILES}
        for path in JS_FILES:
            src = strip_js_comments(read(path))
            for names, spec in named_re.findall(src):
                target = (path.parent / spec).resolve()
                available = exports.get(target)
                self.assertIsNotNone(available, f"{path.name}: unknown module {spec}")
                for name in (n.strip().split(" as ")[0].strip() for n in names.split(",")):
                    if name:
                        self.assertIn(name, available, f"{path.name}: '{name}' is not exported by {spec}")

    def test_only_novnc_is_imported_dynamically(self):
        seen = []
        for path in JS_FILES:
            src = strip_js_comments(read(path))
            for arg in DYNAMIC_IMPORT_RE.findall(src):
                seen.append((path.name, arg))
        self.assertEqual(seen, [("desktop.js", "NOVNC_URL")])
        self.assertIn("const NOVNC_URL = '/novnc/core/rfb.js';", read(WEB / "js" / "desktop.js"))

    def test_no_html_string_sinks_or_eval(self):
        banned = [r"\binnerHTML\b", r"\bouterHTML\b", r"insertAdjacentHTML", r"document\.write",
                  r"\beval\s*\(", r"new\s+Function\b", r"setAttribute\(\s*['\"]style['\"]",
                  r"\.cssText\b", r"DOMParser", r"createContextualFragment", r"\bsrcdoc\b",
                  r"setTimeout\(\s*['\"`]", r"setInterval\(\s*['\"`]"]
        for path in JS_FILES:
            src = strip_js_comments(read(path))
            for pattern in banned:
                self.assertIsNone(re.search(pattern, src), f"{path.name}: forbidden construct /{pattern}/")

    def test_fetch_goes_through_the_api_wrapper(self):
        """Only api.js (JSON wrapper with X-Cybertron + 401 handling) and events.js (SSE) call fetch."""
        for path in JS_FILES:
            src = strip_js_comments(read(path))
            if path.name in ("api.js", "events.js"):
                continue
            self.assertIsNone(re.search(r"(?<![\w.])fetch\s*\(", src), f"{path.name} calls fetch() directly")
            self.assertNotIn("XMLHttpRequest", src, f"{path.name} uses XMLHttpRequest directly")
        api = read(WEB / "js" / "api.js")
        self.assertIn("headers['X-Cybertron'] = '1'", api)
        self.assertIn("xhr.setRequestHeader('X-Cybertron', '1')", api)
        self.assertIn("res.status === 401", api)

    def test_session_key_is_sent_everywhere(self):
        """SPEC 4.1: the cookie alone is not the session. Every request carries X-Cybertron-Key
        from origin-scoped storage; header-less URLs use a ticket or a fetched blob."""
        api = strip_js_comments(read(WEB / "js" / "api.js"))
        self.assertIn("const KEY_HEADER = 'X-Cybertron-Key';", api)
        self.assertIn("if (sentKey) headers[KEY_HEADER] = sentKey;", api)            # fetch wrapper
        self.assertIn("if (sentKey) xhr.setRequestHeader(KEY_HEADER, sentKey);", api)  # upload
        self.assertIn("'/api/ticket'", api)
        self.assertIn("...authHeaders()", strip_js_comments(read(WEB / "js" / "events.js")))   # SSE
        desktop = strip_js_comments(read(WEB / "js" / "desktop.js"))
        self.assertIn("await ticketUrl(`/api/programs/${id}/vnc`)", desktop)      # fresh per connect()
        # No <img> or probe Image points straight at an authenticated URL any more.
        for name in ("desktop.js", "views/grid.js", "views/chat.js"):
            src = strip_js_comments(read(WEB / "js" / name))
            self.assertIsNone(re.search(r"\.src\s*=\s*`/api/", src), name)
            self.assertIn("imageUrl(", src, name)
        files = strip_js_comments(read(WEB / "js" / "views" / "files.js"))
        self.assertIn("download(fileUrl, entry.name)", files)
        login = strip_js_comments(read(WEB / "js" / "login.js"))
        self.assertEqual(login.count("keep(await api.post("), 3)
        settings = strip_js_comments(read(WEB / "js" / "views" / "settings.js"))
        self.assertIn("clearSessionKey();", settings)
        self.assertIn("setSessionKey(reply && reply.session_key);", settings)

    def test_no_external_resources_are_loaded(self):
        """http(s) URLs may appear as text/placeholders, never as something the page loads."""
        loaders = re.compile(r"""(?:src|href)\s*[:=]\s*['"`]https?://|import\s*\(?\s*['"`]https?://|"""
                             r"""url\(\s*['"]?https?://|new\s+(?:WebSocket|EventSource|Worker)\(\s*['"`]""")
        for path in JS_FILES + CSS_FILES:
            src = read(path)
            self.assertIsNone(loaders.search(src), f"{path.name}: loads an external resource")
        for path in CSS_FILES:
            self.assertNotIn("@import", read(path), f"{path.name}: @import")

    def test_local_storage_is_wrapped(self):
        """localStorage can throw (private mode, policy): only the try/catch wrapper touches it."""
        for path in JS_FILES:
            src = strip_js_comments(read(path))
            if path.name == "dom.js":
                self.assertRegex(src, r"try\s*\{[^}]*localStorage\.getItem")
                self.assertRegex(src, r"try\s*\{[^}]*localStorage\.setItem")
                continue
            self.assertNotIn("localStorage", src, f"{path.name}: use dom.js storage.get/set")
            self.assertNotIn("sessionStorage", src, path.name)


# SPEC §4.3 routes, as regexes over the path with ${...} template holes replaced by "{}".
API_ROUTES = [
    r"/api/auth", r"/api/setup", r"/api/login", r"/api/logout", r"/api/password", r"/api/ticket",
    r"/api/state", r"/api/kill", r"/api/events", r"/api/audit(\?limit=\d+)?",
    r"/api/providers", r"/api/providers/{}", r"/api/providers/{}/test", r"/api/providers/{}/models",
    r"/api/programs", r"/api/programs/order", r"/api/programs/{}", r"/api/programs/{}/desktop", r"/api/programs/{}/control",
    r"/api/programs/{}/avatar(\?v={})?", r"/api/programs/{}/vnc", r"/api/programs/{}/screenshot(\?t={})?",
    r"/api/programs/{}/messages", r"/api/programs/{}/messages/{}/image", r"/api/programs/{}/messages/{}/images/{}",
    r"/api/programs/{}/(stop|pause|resume|reset|model-test|clipboard|{})",
    r"/api/approvals", r"/api/approvals/{}",
    r"/api/programs/{}/brain", r"/api/programs/{}/brain/{}", r"/api/brain/shared", r"/api/brain/shared/{}",
    r"/api/programs/{}/brain/(import|review)", r"/api/brain/shared/import",
    r"/api/programs/{}/resources", r"/api/resources/shared",
    r"/api/programs/{}/resources/{}/mcp/test", r"/api/resources/shared/{}/mcp/test(\?program={})?",
    r"/api/programs/{}/resources/{}/mcp/accept", r"/api/resources/shared/{}/mcp/accept",
    r"/api/resources/shared/{}/audience", r"/api/brain/shared/{}/audience",
    r"/api/programs/{}/routines", r"/api/routines/{}", r"/api/routines/{}/run",
    r"/api/programs/{}/files", r"/api/programs/{}/file", r"/api/host", r"/api/settings", r"/api/transcribe",
    r"/api/teams", r"/api/teams/links(\?from={}&to={})?", r"/api/teams/(changes|settings|reach|release)",
    r"/api/teams/units/{}/(pause|resume)", r"/api/teams/messages(\?.*)?", r"/api/teams/chains/{}(/stop)?",
    r"/api/teams/escalations/{}/(answer|close)",
    r"/api/update", r"/api/update/(check|apply|cancel|status|web)", r"/api/features",
    r"/api/templates", r"/api/templates/(file|file/reset|teams|trial|trial/stop)",
    r"/api/templates/{}/(files|trial|{})",  # the last one: urlOf() in teams-gallery-setup.js, checked below
    r"/api/programs/{}/instructions", r"/api/programs/{}/instructions/{}(/reset)?",
    r"/api/secrets", r"/api/secrets/(reset|seen)",
    r"/api/storage", r"/api/storage/(measure|preview|cleanup|limit|compact|stop|settings)",
    r"/api/gpu", r"/api/gpu/(on|off|pause|resume|stop|test|clear-halt|converter|models|remove-install|ollama)",
    r"/api/gpu/(workspace|log|units)", r"/api/gpu/units/{}", r"/api/gpu/jobs/{}/{}/cancel",
    r"/api/programs/{}/code", r"/api/programs/{}/code/(rules|settings|file|sessions)", r"/api/programs/{}/code/sessions/{}",
    r"/api/programs/{}/code/sessions/{}/(messages|stop|diff)",
    r"/api/admin/[\w/{}-]+(\?[\w={}&-]*)?",         # test_admin_routes.py compares these with the server's routes
]
API_ROUTE_RES = [re.compile("^" + r.replace("{}", r"\{\}") + "$") for r in API_ROUTES]


def api_paths(src: str) -> set[str]:
    paths = set()
    for literal in re.findall(r"""(?<![\w.])(/api/[^'"`\s]*)['"`]""", src):
        depth, out = 0, []
        i = 0
        while i < len(literal):
            if literal.startswith("${", i):
                depth += 1
                if depth == 1:
                    out.append("{}")
                i += 2
                continue
            if literal[i] == "}" and depth:
                depth -= 1
            elif not depth:
                out.append(literal[i])
            i += 1
        paths.add("".join(out))
    return paths


class ApiContractTests(unittest.TestCase):
    def test_every_api_path_is_in_the_contract(self):
        used = set()
        for path in JS_FILES:
            for api_path in api_paths(strip_js_comments(read(path))):
                used.add(api_path)
                self.assertTrue(any(r.match(api_path) for r in API_ROUTE_RES),
                                f"{path.name}: {api_path} is not a route in SPEC §4.3")
        # ...and the UI covers the contract (every screen in §5 is wired to its endpoints).
        for needed in ("/api/state", "/api/kill", "/api/events", "/api/providers/{}/test",
                       "/api/providers/{}/models", "/api/programs/{}/desktop", "/api/programs/{}/control",
                       "/api/programs/{}/vnc", "/api/programs/{}/messages", "/api/programs/{}/stop",
                       "/api/programs/{}/reset", "/api/programs/{}/messages/{}/image", "/api/approvals/{}",
                       "/api/programs/{}/brain", "/api/brain/shared", "/api/programs/{}/resources",
                       "/api/programs/{}/routines", "/api/routines/{}/run", "/api/programs/{}/files",
                       "/api/programs/{}/file", "/api/audit?limit=200", "/api/setup", "/api/login",
                       "/api/logout", "/api/auth", "/api/ticket", "/api/resources/shared",
                       "/api/programs/{}/resources/{}/mcp/test", "/api/resources/shared/{}/mcp/test",
                       "/api/resources/shared/{}/mcp/test?program={}", "/api/resources/shared/{}/audience",
                       "/api/brain/shared/{}/audience", "/api/host", "/api/settings", "/api/transcribe",
                       "/api/update", "/api/update/check", "/api/update/apply", "/api/update/cancel",
                       "/api/update/status", "/api/storage", "/api/storage/measure", "/api/storage/preview", "/api/storage/cleanup",
                       "/api/storage/limit", "/api/storage/compact", "/api/storage/stop", "/api/storage/settings",
                       "/api/gpu", "/api/gpu/on", "/api/gpu/off", "/api/gpu/pause",
                       "/api/gpu/resume", "/api/gpu/stop", "/api/gpu/test", "/api/gpu/clear-halt",
                       "/api/gpu/converter", "/api/gpu/models", "/api/gpu/remove-install", "/api/gpu/ollama",
                       "/api/gpu/jobs/{}/{}/cancel", "/api/gpu/workspace", "/api/gpu/log", "/api/gpu/units",
                       "/api/gpu/units/{}",
                       "/api/templates", "/api/templates/{}/files", "/api/templates/file", "/api/templates/file/reset",
                       "/api/templates/teams", "/api/templates/{}/trial", "/api/templates/trial", "/api/templates/trial/stop",
                       "/api/programs/{}/instructions", "/api/programs/{}/instructions/{}", "/api/programs/{}/instructions/{}/reset"):
            self.assertIn(needed, used, f"the UI never calls {needed}")
        setup = strip_js_comments(read(WEB / "js" / "views" / "teams-gallery-setup.js"))
        self.assertEqual(set(re.findall(r"urlOf\(team, '(\w+)'\)", setup)), {"fit", "teams"})

    def test_request_bodies_use_contract_field_names(self):
        def src(name):
            return strip_js_comments(read(WEB / "js" / name))
        self.assertIn("{ decision, always: Boolean(always) }", src("approvals.js"))
        self.assertIn("{ holder }", src("desktop.js"))
        self.assertIn("{ action }", src("desktop.js"))
        self.assertIn("{ on: turnOn }", src("app.js"))
        self.assertIn("{ text }", src("views/chat.js"))
        self.assertIn("{ before, limit: PAGE }", src("messages.js"))
        self.assertIn("{ resources }", src("views/resources.js"))
        model = src("resource-model.js")
        for field in ("transport:", "enabled:", "timeout_seconds:", "disabled_tools:", "url:", "headers:",
                      "verify_tls:", "command:", "args:", "env:", "cwd:"):
            self.assertIn(field, model, f"resource-model.js never sends mcp.{field}")
        self.assertIn("{ token, password, session_key: true }", src("login.js"))
        self.assertIn("{ password, session_key: true }", src("login.js"))
        self.assertIn("session_key: true", src("views/settings.js"))
        wizard = src("wizard.js")
        for field in ("name:", "role:", "color:", "provider_id:", "model:", "approval_mode:", "identity:"):
            self.assertIn(field, wizard)

    def test_sse_event_types_are_handled(self):
        store = strip_js_comments(read(WEB / "js" / "store.js"))
        for event in ("program.updated", "program.deleted", "message.created", "message.delta", "message.updated", "message.deleted",
                      "approval.created", "approval.resolved", "grid.updated", "providers.updated",
                      "brain.updated", "resources.updated", "settings.updated", "storage.updated",
                      "teams.updated", "team.chain", "team.message", "gpu.updated",
                      "code.session", "code.session_deleted", "code.message", "code.delta", "code.changes",
                      "template.team", "template.trial"):
            self.assertIn(f"case '{event}':", store, f"store.js does not handle {event}")

    def test_rfb_usage_matches_novnc_13(self):
        desktop = strip_js_comments(read(WEB / "js" / "desktop.js"))
        for needle in ("new RFB(screen, url, { shared: true })", "scaleViewport = true",
                       "resizeSession = false", ".viewOnly =",
                       "addEventListener('connect'", "addEventListener('disconnect'",
                       "addEventListener('credentialsrequired'", ".focus()"):
            self.assertIn(needle, desktop)


TOKENS = {
    "--bg": "#05070a", "--cyan": "#00e5ff", "--orange": "#ff8a00", "--red": "#ff2a4d",
    "--ok": "#7be36a", "--text": "#cfefff", "--muted": "#7896a8",
    "--line": "rgba(0,229,255,0.35)", "--panel": "rgba(3,14,21,0.86)", "--grid": "rgba(0,229,255,0.08)",
}


class CssTests(unittest.TestCase):
    def test_tron_tokens_match_the_contract(self):
        css = read(WEB / "css" / "tron.css")
        root = re.search(r":root\s*\{(.*?)\n\}", css, re.S)
        self.assertIsNotNone(root)
        declared = {}
        for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", root.group(1)):
            declared[name] = value.replace(" ", "").lower()
        for name, value in TOKENS.items():
            self.assertEqual(declared.get(name), value, f"token {name}")

    def test_tron_signature_effects_present(self):
        css = "\n".join(read(p) for p in CSS_FILES)
        self.assertIn("perspective(", css, "perspective grid floor")
        self.assertIn("repeating-linear-gradient", css, "scanlines")
        self.assertIn("@keyframes tracer", css, "tracer border animation")
        self.assertIn("conic-gradient(from var(--angle)", css)
        self.assertRegex(css, r"\.program-item\.st-working::before", "tracer on the working program")
        self.assertIn("text-transform: uppercase", css)
        self.assertIn("letter-spacing", css)
        self.assertIn(":focus-visible", css, "visible keyboard focus")

    def test_reduced_motion_is_respected(self):
        css = read(WEB / "css" / "tron.css")
        block = re.search(r"@media \(prefers-reduced-motion: reduce\)\s*\{(.*)\}\s*$", css, re.S)
        self.assertIsNotNone(block)
        self.assertIn("animation: none !important", block.group(1))
        self.assertIn("transition: none !important", block.group(1))

    def test_status_colours_cover_every_program_status(self):
        css = read(WEB / "css" / "tron.css")
        for status in ("offline", "starting", "idle", "working", "waiting_user", "waiting_approval",
                       "paused", "error"):
            self.assertIn(f".st-{status}", css, f"no colour for status {status}")
        dom = read(WEB / "js" / "dom.js")
        for status in ("offline", "starting", "idle", "working", "waiting_user", "waiting_approval",
                       "paused", "error"):
            self.assertRegex(dom, rf"\b{status}: '", f"no label for status {status}")

    def test_braces_balance(self):
        for path in CSS_FILES:
            css = re.sub(r"/\*.*?\*/", "", read(path), flags=re.S)
            self.assertEqual(css.count("{"), css.count("}"), f"{path.name}: unbalanced braces")

    def test_pane_becomes_overlay_at_1100(self):
        css = read(WEB / "css" / "app.css")
        block = re.search(r"@media \(max-width: 1100px\)\s*\{(.*?)\n\}", css, re.S)
        self.assertIsNotNone(block)
        self.assertRegex(block.group(1), r"\.computer\s*\{[^}]*position:\s*fixed")
        self.assertIn("(max-width: 1100px)", read(WEB / "js" / "desktop.js"))

    def test_classes_used_in_js_are_styled(self):
        css = "\n".join(re.sub(r"/\*.*?\*/", "", read(p), flags=re.S) for p in CSS_FILES)
        defined = set(re.findall(r"\.(-?[A-Za-z_][\w-]*)", css))
        # Structural hooks that deliberately carry no rules of their own.
        unstyled_ok = {
            "account-card", "avatar-text", "program-settings", "chip-label", "live-text", "model-input",
            "msg-question", "msg-tool", "progress-text", "provider-select", "rail-label", "resources",
            "tile-status-text", "wizard-error", "wizard-modal",
        }
        missing = {}
        literal_re = re.compile(r"""\bclass:\s*(?:'([^'$]*)'|\[([^\]]*)\])""")
        cls_re = re.compile(r"""\bcls:\s*'([^'$]*)'""")
        list_re = re.compile(r"""classList\.(?:add|remove|toggle)\(\s*'([^'$]+)'""")
        for path in JS_FILES:
            src = strip_js_comments(read(path))
            names = set()
            for plain, array in literal_re.findall(src):
                if plain:
                    names.update(plain.split())
                # Only array items and ternary branches, not strings being compared or passed.
                array = re.sub(r"`[^`]*`", "", array)
                for piece in re.findall(r"(?:^|[\[,?:])\s*'([^'$]*)'", array):
                    names.update(piece.split())
            for value in cls_re.findall(src):
                names.update(value.split())
            names.update(list_re.findall(src))
            for name in names:
                if not re.fullmatch(r"-?[A-Za-z_][\w-]*", name):
                    continue
                if name not in defined and name not in unstyled_ok:
                    missing.setdefault(name, path.name)
        self.assertEqual(missing, {}, "classes used in JS without any CSS rule")


class SharedResourcesTests(unittest.TestCase):
    """Settings has a Shared resources tab right after Shared brain, and it is the same editor
    as a program's Resources tab (one implementation, two lists)."""

    def test_settings_tab_follows_shared_brain(self):
        settings = strip_js_comments(read(WEB / "js" / "views" / "settings.js"))
        ids = re.findall(r"\{ id: '([\w-]+)', label:", settings)
        self.assertIn("shared-resources", ids)
        self.assertEqual(ids.index("shared-resources"), ids.index("brain") + 1)
        self.assertIn("label: 'Shared resources', mount: mountSharedResources", settings)

    def test_one_editor_serves_both_lists(self):
        resources = strip_js_comments(read(WEB / "js" / "views" / "resources.js"))
        self.assertEqual(resources.count("export function mountResourceEditor("), 1)
        self.assertEqual(resources.count("mountResourceEditor(container, {"), 2)
        self.assertEqual(resources.count("api.put("), 3,
                         "one PUT for the list, one for the access switches, one for \"Shared with\"")
        self.assertIn("openSettings('shared-resources')", resources)
        self.assertIn("{ pane, navigate, openSettings }", strip_js_comments(read(WEB / "js" / "app.js")))

    def test_mcp_tools_have_an_icon(self):
        dom = read(WEB / "js" / "dom.js")
        self.assertRegex(dom, r"\bplug: \[")
        self.assertIn("return 'plug';", read(WEB / "js" / "tools.js"))


if __name__ == "__main__":
    unittest.main()
