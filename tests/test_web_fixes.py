"""Regression guards for reviewed UI defects (static: the UI has no JS test runner).

Each test pins the shape of a fix so a later edit cannot quietly bring the defect back.
Behaviour of the timeline cache is tested for real in test_web_messages.py.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"


def js(name: str) -> str:
    from test_web_static import strip_js_comments  # same directory; pytest puts it on sys.path
    return strip_js_comments((WEB / "js" / name).read_text(encoding="utf-8"))


def css(name: str) -> str:
    return re.sub(r"/\*.*?\*/", "", (WEB / "css" / name).read_text(encoding="utf-8"), flags=re.S)


def body_of(src: str, start: str) -> str:
    """Text of the brace block that follows `start` (function body, handler, ...)."""
    at = src.index(start)
    open_at = src.index("{", at + len(start) - 1 if start.endswith("{") else at)
    depth = 0
    for i in range(open_at, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[open_at:i + 1]
    raise AssertionError(f"unterminated block after {start!r}")


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.src = js("desktop.js")

    def test_clipboard_needs_control(self):
        # noVNC 1.3 clipboardPasteFrom() returns silently while viewOnly: the button is gated on
        # control and the send handler re-checks before the call and before the success toast.
        self.assertIn("pasteBtn.disabled = !(liveNow && mine)", self.src)
        self.assertNotIn("pasteBtn.disabled = !liveNow;", self.src)
        self.assertRegex(self.src, r"canPaste = \(\) => Boolean\(rfb && !rfb\.viewOnly")
        handler = body_of(self.src, "sendBtn.addEventListener('click', () => {")
        guard = handler.index("if (!canPaste())")
        paste = handler.index("rfb.clipboardPasteFrom(")
        success = handler.index("Sent to the desktop clipboard.")
        self.assertLess(guard, paste)
        self.assertLess(paste, success)
        # The refusal keeps the dialog (and the typed text) open.
        refusal = handler[guard:paste]
        self.assertIn("return;", refusal)
        self.assertNotIn("modal.close()", refusal)
        self.assertNotIn("Take control and press Ctrl+V", self.src)
        # Never flip viewOnly just to paste (it would bypass the control model).
        self.assertNotIn("viewOnly = false;\n        rfb.clipboardPasteFrom", self.src)

    def test_narrow_breakpoint_hands_control_back(self):
        handler = body_of(self.src, "narrow.addEventListener('change', () => {")
        self.assertLess(handler.index("releaseControl(programId)"), handler.index("open = false"))

    def test_logout_hands_control_back_first(self):
        self.assertIn("export function handBackAll()", self.src)
        self.assertIn("program.control === 'user'", body_of(self.src, "export function handBackAll() {"))
        settings = js("views/settings.js")
        handler = body_of(settings, "logoutBtn.addEventListener('click', async () => {")
        self.assertLess(handler.index("await handBackAll()"), handler.index("'/api/logout'"))

    def test_pane_cannot_be_narrower_than_its_header(self):
        match = re.search(r"const MIN_WIDTH = (\d+);", self.src)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(int(match.group(1)), 380)
        # 1101px is the narrowest window with a docked pane: sidebar 260 + centre 400 must fit.
        self.assertLessEqual(int(match.group(1)), 1101 - 260 - 400)
        self.assertIn("controlBtn.setAttribute('aria-label'", self.src)


class ModalTests(unittest.TestCase):
    def setUp(self):
        self.src = js("modal.js")

    def test_toasts_survive_the_dialog_they_were_shown_in(self):
        close = body_of(self.src, "function close() {")
        closed = close.index("dialog.close()")
        rescue = close.index("dialog.contains(toasts)")
        removed = close.index("dialog.remove()")
        hook = close.index("onClose()")
        self.assertLess(closed, rescue)   # pick the new parent once this dialog is no longer open
        self.assertLess(rescue, removed)  # move the container out before the dialog goes
        self.assertLess(removed, hook)
        self.assertIn("toastParent()", close)

    def test_dialogs_have_an_accessible_name(self):
        self.assertIn("'aria-labelledby', titleEl.id", self.src)
        self.assertIn("'aria-label', fallbackLabel", self.src)  # empty title (image lightbox)
        self.assertRegex(self.src, r"id: uid\('modal-title'\)")
        at_confirm = self.src.index("export function confirmDialog(")
        at_prompt = self.src.index("export function promptDialog(")
        at_toasts = self.src.index("function toastParent()")
        self.assertIn("describedBy:", self.src[at_confirm:at_prompt])
        self.assertIn("describedBy:", self.src[at_prompt:at_toasts])
        # Native <dialog>.showModal() already provides the role and modality.
        self.assertNotIn("aria-modal", self.src)
        self.assertIn("label: 'Image preview'", js("views/chat.js"))


class BrainEditorTests(unittest.TestCase):
    def setUp(self):
        self.src = js("views/brain.js")

    def test_save_does_not_refetch_the_file(self):
        save = body_of(self.src, "async function save() {")
        self.assertNotIn("updatedAt = undefined", save)
        self.assertIn("res.updated_at", save)
        self.assertNotIn("openFile(", save)
        self.assertNotIn("quiet: true", self.src)

    def test_background_refresh_never_overwrites_typing(self):
        refresh = body_of(self.src, "async function refreshOpen(meta) {")
        fetched = refresh.index("await api.get(")
        same_file = refresh.index("current !== target")
        typed = refresh.index("textarea.value !== target.original")
        write = refresh.index("textarea.value = content")
        self.assertLess(fetched, same_file)
        self.assertLess(same_file, typed)
        self.assertLess(typed, write)
        self.assertIn("return;", refresh[typed:write])
        self.assertIn("setSelectionRange", refresh[write:])  # the caret stays where it was

    def test_only_the_latest_open_applies(self):
        opener = body_of(self.src, "async function openFile(scopeName, name) {")
        self.assertIn("const seq = ++openSeq", opener)
        self.assertLess(opener.index("await api.get("), opener.index("seq !== openSeq"))


class SmallFixTests(unittest.TestCase):
    def test_sidebar_patches_rows_in_place(self):
        src = js("views/sidebar.js")
        self.assertNotIn("clear(list)", src)
        self.assertIn("const rows = new Map()", src)
        render = body_of(src, "function render() {")
        self.assertIn("list.children[index] !== row.li", render)  # rows move only when out of place
        patch = body_of(src, "function patchRow(row, program) {")
        self.assertIn("row.link.className !== cls", patch)

    def test_wizard_enter_and_discard_guard(self):
        src = js("wizard.js")
        self.assertIn("id: 'wizard-form'", src)
        self.assertIn("nextBtn.setAttribute('form', form.id)", src)
        # With the button associated, an extra requestSubmit() on click would submit twice.
        self.assertNotIn("requestSubmit", src)
        self.assertIn("guard: confirmClose", src)
        guard = body_of(src, "function confirmClose() {")
        self.assertIn("if (creating) return false;", guard)
        self.assertIn("confirmDialog(", guard)
        self.assertTrue(guard.rstrip("} \n").endswith("return false;"))

    def test_settings_save_does_not_write_back_a_stale_allow_list(self):
        src = js("views/programsettings.js")
        self.assertNotIn("allowed_tools: allowed", src)
        self.assertIn("if (dropping.length) body.allowed_tools = shownAllowed();", src)
        handler = body_of(src, "subs.on('program', (updated) => {")
        self.assertIn("renderAllowed()", handler)
        self.assertNotIn("!dirty", handler)

    def test_empty_assistant_message_renders_nothing(self):
        src = js("views/chat.js")
        self.assertIn("if (!hasContent && !hasReasoning && !message.streaming) el.hidden = true;", src)
        self.assertIn("hidden: !hasContent", src)


class LayoutCssTests(unittest.TestCase):
    def setUp(self):
        self.app = css("app.css")

    def test_fullscreen_overrides_the_overlay_width(self):
        rule = re.search(r"body\.desktop-full \.computer\s*\{([^}]*)\}", self.app)
        self.assertIsNotNone(rule)
        self.assertRegex(rule.group(1), r"inset:\s*0")
        self.assertRegex(rule.group(1), r"width:\s*auto")
        self.assertRegex(rule.group(1), r"box-shadow:\s*none")

    def test_tabs_compact_in_a_narrow_centre(self):
        base = self.app.index(".tab {")
        blocks = [m for m in re.finditer(r"@container centre \(max-width: (\d+)px\)\s*\{", self.app)]
        compact = [m for m in blocks if ".tab {" in self.app[m.end():m.end() + 200]]
        self.assertGreaterEqual(len(compact), 2)
        for m in compact:
            self.assertGreater(m.start(), base, "the compact rule must come after the base .tab rule")
        # One step must cover the default layout at 1280x720 (centre 457px), one the 400px minimum.
        widths = sorted(int(m.group(1)) for m in compact)
        self.assertGreaterEqual(widths[-1], 506)
        self.assertGreaterEqual(widths[0], 400)

    def test_pane_header_adapts_to_its_width(self):
        computer = re.search(r"\n\.computer\s*\{([^}]*)\}", self.app)
        self.assertIsNotNone(computer)
        self.assertRegex(computer.group(1), r"container:\s*pane\s*/\s*inline-size")
        self.assertRegex(self.app, r"@container pane \(max-width: \d+px\)\s*\{\s*\.pane-actions > button:first-child \.btn-label\s*\{\s*display:\s*none")
        heading = re.search(r"\.pane-heading\s*\{([^}]*)\}", self.app)
        self.assertRegex(heading.group(1), r"overflow:\s*hidden")


if __name__ == "__main__":
    unittest.main()
