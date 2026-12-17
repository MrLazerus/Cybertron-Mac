"""Shared tool schemas and path constants."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ("common", "programd"):
    p = os.path.join(ROOT, sub)
    if p not in sys.path:
        sys.path.insert(0, p)

from cybertron_common import paths, toolspecs  # noqa: E402

SPEC_TOOLS = [
    "shell_exec", "shell_background", "shell_job", "file_read", "file_write", "file_edit",
    "file_list", "image_view", "browser_navigate", "browser_snapshot", "browser_click", "browser_type",
    "browser_press", "browser_scroll", "browser_back", "browser_tabs", "browser_eval",
    "browser_wait", "desktop_screenshot", "desktop_click", "desktop_type", "desktop_key",
    "desktop_launch", "desktop_windows",
]


class ToolspecTests(unittest.TestCase):
    def test_exact_tool_set(self):
        self.assertEqual([t["function"]["name"] for t in toolspecs.PROGRAM_TOOLS], SPEC_TOOLS)

    def test_schema_shape(self):
        for tool in toolspecs.PROGRAM_TOOLS:
            self.assertEqual(tool["type"], "function")
            fn = tool["function"]
            self.assertTrue(fn["description"])
            params = fn["parameters"]
            self.assertEqual(params["type"], "object")
            for req in params["required"]:
                self.assertIn(req, params["properties"], fn["name"])
            for prop in params["properties"].values():
                self.assertIn(prop["type"], ("string", "integer", "number", "boolean"))

    def test_classes(self):
        self.assertEqual(set(toolspecs.TOOL_CLASS), set(SPEC_TOOLS))
        self.assertTrue(set(toolspecs.TOOL_CLASS.values()) <= {"read", "write", "screen"})
        self.assertEqual(toolspecs.SCREEN_TOOLS,
                         {n for n in SPEC_TOOLS if n.startswith(("browser_", "desktop_"))})
        for name in toolspecs.SCREEN_TOOLS:
            self.assertEqual(toolspecs.TOOL_CLASS[name], "screen")
        self.assertEqual(toolspecs.TOOL_CLASS["file_read"], "read")
        self.assertEqual(toolspecs.TOOL_CLASS["shell_exec"], "write")

    def test_required_args(self):
        req = {t["function"]["name"]: t["function"]["parameters"]["required"] for t in toolspecs.PROGRAM_TOOLS}
        self.assertEqual(req["shell_exec"], ["command"])
        self.assertEqual(req["file_edit"], ["path", "old", "new"])
        self.assertEqual(req["browser_type"], ["ref", "text"])
        self.assertEqual(req["desktop_click"], ["x", "y"])
        self.assertEqual(req["browser_snapshot"], [])


class PathTests(unittest.TestCase):
    def test_slug(self):
        for good in ("a", "scout", "program-2", "a" * 24):
            self.assertTrue(paths.valid_slug(good), good)
        for bad in ("", "A", "1a", "-a", "a" * 25, "a_b", "a/b", "a b", None):
            self.assertFalse(paths.valid_slug(bad), bad)

    def test_layout(self):
        self.assertEqual(paths.program_user("scout"), "program-scout")
        self.assertEqual(str(paths.program_home("scout")), "/home/program-scout")
        self.assertEqual(paths.cdp_port(10), 9310)
        self.assertEqual(paths.SERVER_PORT, 7717)
        self.assertTrue(str(paths.programd_socket("scout")).endswith("/scout/programd.sock"))
        self.assertTrue(str(paths.vnc_socket("scout")).endswith("/scout/vnc.sock"))
        self.assertTrue(str(paths.program_conf("scout")).endswith("/programs/scout.conf"))
        self.assertTrue(str(paths.program_env("scout")).endswith("/programs/scout.env"))
        self.assertEqual(paths.desktop_unit("scout"), "cybertron-desktop@scout.service")
        self.assertEqual(paths.programd_unit("scout"), "cybertron-programd@scout.service")

    def test_parse_kv(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as fh:
            fh.write("# comment\nA=1\nB = two words \nexport C='q'\nD=\"x=y\"\nbad line\n\n")
            name = fh.name
        try:
            self.assertEqual(paths.parse_kv_file(name), {"A": "1", "B": "two words", "C": "q", "D": "x=y"})
        finally:
            os.unlink(name)
        self.assertEqual(paths.parse_kv_file("/nonexistent/file"), {})


if __name__ == "__main__":
    unittest.main()
