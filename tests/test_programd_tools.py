"""programd shell and file tools, the dispatcher and the HTTP layer over a unix socket."""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ("common", "programd"):
    p = os.path.join(ROOT, sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import aiohttp  # noqa: E402

from cybertron_programd.config import Config  # noqa: E402
from cybertron_programd.files import PathOutsideHome, confine_to_home  # noqa: E402
from cybertron_programd.result import TEXT_CAP, ToolError, cap_text  # noqa: E402
from cybertron_programd.server import serve  # noqa: E402
from cybertron_programd.shell import TerminalLog, _MarkerFilter  # noqa: E402
from cybertron_programd.tools import ToolRunner, coerce_args  # noqa: E402


def make_config(base: Path) -> Config:
    home = base / "home"
    home.mkdir(parents=True, exist_ok=True)
    env_file = base / "program.env"
    env_file.write_text("CY_SECRET=s3cr3t\n# c\nOTHER=two words\n")
    return Config(slug="testprogram", home=Path(os.path.realpath(home)), socket_path=base / "b.sock",
                  display="", cdp_port=1, geometry="1280x800", env_file=env_file,
                  browser_file=base / "no-browser-file")


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        self.cfg = make_config(self.base)
        self.cfg.ensure_dirs()
        self.runner = ToolRunner(self.cfg)
        self.home = self.cfg.home

    async def asyncTearDown(self):
        await self.runner.close()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    async def tool(self, name, **args):
        return await self.runner.run("c-" + name, name, args)


class WhereTests(Base):
    """POST /v1/paths: what the rules of the user are held against."""

    async def test_links_and_the_working_directory(self):
        from cybertron_programd.server import _where
        (self.home / "Projects").mkdir()
        (self.home / "Documents").mkdir()
        (self.home / "Documents" / "b").write_text("x")
        (self.home / "Projects" / "link").symlink_to(self.home / "Documents")
        home, projects = str(self.home), self.home / "Projects"

        def where(raw, cwd=projects):
            found = _where(self.home, cwd, raw)
            return found["location"].removeprefix(home), found["real"].removeprefix(home), found["exists"]
        self.assertEqual(where("link"), ("/Projects/link", "/Documents", True))
        self.assertEqual(where("link/"), ("/Projects/link", "/Documents", True))
        self.assertEqual(where("link/b"), ("/Documents/b", "/Documents/b", True))
        self.assertEqual(where("link/../x"), ("/x", "/x", False))         # as the system sees it, not as it is written
        self.assertEqual(where("../Documents/."), ("/Documents", "/Documents", True))
        self.assertEqual(where("~/new/deep"), ("/new/deep", "/new/deep", False))
        self.assertEqual(where("/")[:2], ("/", "/"))


class ShellTests(Base):
    async def test_basic_and_exit_code(self):
        r = await self.tool("shell_exec", command="echo hello; echo err >&2")
        self.assertTrue(r.ok)
        self.assertIn("exit code: 0", r.text)
        self.assertIn("hello", r.text)
        self.assertIn("err", r.text)
        self.assertNotIn("CYCWD", r.text)
        r = await self.tool("shell_exec", command="exit 3")
        self.assertIn("exit code: 3", r.text)
        self.assertEqual(r.meta["exit_code"], 3)
        r = await self.tool("shell_exec", command="true")
        self.assertIn("(no output)", r.text)

    async def test_persistent_cwd(self):
        (self.home / "proj" / "sub").mkdir(parents=True)
        r = await self.tool("shell_exec", command="cd proj && pwd")
        self.assertIn(str(self.home / "proj"), r.text)
        r = await self.tool("shell_exec", command="pwd")
        self.assertEqual(r.text.splitlines()[1], str(self.home / "proj"))
        # cd followed by exit still sticks (EXIT trap)
        r = await self.tool("shell_exec", command="cd sub; exit 0")
        r = await self.tool("shell_exec", command="pwd")
        self.assertEqual(r.text.splitlines()[1], str(self.home / "proj" / "sub"))
        # explicit cwd
        r = await self.tool("shell_exec", command="pwd", cwd=str(self.home))
        self.assertEqual(r.text.splitlines()[1], str(self.home))
        r = await self.tool("shell_exec", command="pwd", cwd="/definitely/not/here")
        self.assertFalse(r.ok)
        # file tools resolve relative paths against the shell cwd
        await self.tool("shell_exec", command="cd proj")
        r = await self.tool("file_write", path="rel.txt", content="x")
        self.assertTrue((self.home / "proj" / "rel.txt").exists(), r.text)

    async def test_cwd_removed(self):
        (self.home / "gone").mkdir()
        await self.tool("shell_exec", command="cd gone")
        (self.home / "gone").rmdir()
        r = await self.tool("shell_exec", command="pwd")
        self.assertTrue(r.ok)
        self.assertIn("no longer exists", r.text)

    async def test_env_file_and_multiline(self):
        r = await self.tool("shell_exec", command='echo "$CY_SECRET/$OTHER"\ncat <<EOT\nheredoc line\nEOT')
        self.assertIn("s3cr3t/two words", r.text)
        self.assertIn("heredoc line", r.text)
        r = await self.tool("shell_exec", command="echo 'unterminated")
        self.assertTrue(r.ok)
        self.assertNotEqual(r.meta["exit_code"], 0)

    async def test_timeout_kills_group(self):
        marker = self.home / "survivor"
        t0 = time.monotonic()
        r = await self.tool("shell_exec", command=f"(sleep 3; touch {marker}) & sleep 30", timeout_s=1)
        self.assertLess(time.monotonic() - t0, 8)
        self.assertFalse(r.ok)
        self.assertIn("timed out", r.text)
        await asyncio.sleep(3.2)
        self.assertFalse(marker.exists(), "child of the timed-out command survived")

    async def test_background_child_does_not_hang(self):
        t0 = time.monotonic()
        r = await self.tool("shell_exec", command="sleep 20 & echo started")
        self.assertLess(time.monotonic() - t0, 5)
        self.assertIn("started", r.text)
        await self.tool("shell_exec", command="pkill -f 'sleep 20' || true")

    async def test_cancel(self):
        task = asyncio.create_task(self.runner.run("call-x", "shell_exec", {"command": "sleep 30"}))
        await asyncio.sleep(0.5)
        self.assertTrue(await self.runner.cancel("call-x"))
        r = await asyncio.wait_for(task, 8)
        self.assertFalse(r.ok)
        self.assertIn("cancelled", r.text.lower())
        self.assertFalse(await self.runner.cancel("call-x"))

    async def test_terminal_log_and_cap(self):
        await self.tool("shell_exec", command="echo visible-in-log")
        log = self.cfg.terminal_log.read_text()
        self.assertIn("$ echo visible-in-log", log)
        self.assertIn("visible-in-log\n", log)
        self.assertNotIn("CYCWD", log)
        r = await self.tool("shell_exec", command="seq 1 20000")
        wire = r.to_wire()
        self.assertLessEqual(len(wire["text"]), TEXT_CAP + 200)
        self.assertIn("characters cut", wire["text"])
        self.assertIn("20000", wire["text"])
        self.assertTrue(wire["text"].startswith("exit code: 0\n1\n2\n"))

    async def test_background_jobs(self):
        r = await self.tool("shell_background", command="echo job-out; sleep 30")
        self.assertTrue(r.ok, r.text)
        job_id = r.meta["job_id"]
        await asyncio.sleep(0.6)
        r = await self.tool("shell_job", job_id=job_id)
        self.assertIn("running", r.text)
        self.assertIn("job-out", r.text)
        r = await self.tool("shell_job", job_id=job_id, action="kill")
        self.assertIn("killed", r.text)
        r = await self.tool("shell_job", job_id=job_id, action="read")
        self.assertIn("killed", r.text)
        r = await self.tool("shell_background", command="echo quick; exit 4")
        await asyncio.sleep(0.6)
        r = await self.tool("shell_job", job_id=r.meta["job_id"])
        self.assertIn("exit code 4", r.text)
        r = await self.tool("shell_job", job_id="ffffff")
        self.assertFalse(r.ok)
        r = await self.tool("shell_job", job_id="../etc")
        self.assertFalse(r.ok)

    def test_marker_filter_split(self):
        mark, end = b"\x1eCYCWD-ab:", b"\x1e"
        stream = b"hello\nworld" + mark + b"/some/dir" + end
        for size in (1, 2, 3, 7, 100):
            f = _MarkerFilter(mark, end)
            out = b"".join(f.feed(stream[i:i + size]) for i in range(0, len(stream), size)) + f.flush()
            self.assertEqual(out, b"hello\nworld")
            self.assertEqual(f.cwd, "/some/dir")
        f = _MarkerFilter(mark, end)
        self.assertEqual(f.feed(b"abc\x1eNG") + f.flush(), b"abc\x1eNG")
        self.assertIsNone(f.cwd)

    def test_log_rotation(self):
        path = self.base / "t.log"
        tl = TerminalLog(path, max_bytes=1000)
        for _ in range(30):
            tl.write("x" * 99 + "\n")
        self.assertTrue(path.with_name("t.log.1").exists())
        self.assertLessEqual(path.stat().st_size, 1100)
        self.assertIn("rotated", path.read_text())


class FileTests(Base):
    async def test_write_read_edit_list(self):
        r = await self.tool("file_write", path="notes/a.txt", content="one\ntwo\nthree\ntwo\n")
        self.assertTrue(r.ok, r.text)
        self.assertEqual((self.home / "notes/a.txt").read_text(), "one\ntwo\nthree\ntwo\n")
        r = await self.tool("file_read", path="notes/a.txt")
        self.assertIn("     1\tone", r.text)
        self.assertIn("     4\ttwo", r.text)
        r = await self.tool("file_read", path="notes/a.txt", offset=2, limit=1)
        self.assertIn("     2\ttwo", r.text)
        self.assertNotIn("three", r.text)
        self.assertIn("offset=3", r.text)
        r = await self.tool("file_edit", path="notes/a.txt", old="two", new="2")
        self.assertFalse(r.ok)
        self.assertIn("2 times", r.text)
        r = await self.tool("file_edit", path="notes/a.txt", old="nope", new="x")
        self.assertFalse(r.ok)
        self.assertIn("not found", r.text)
        r = await self.tool("file_edit", path="notes/a.txt", old="three", new="3")
        self.assertTrue(r.ok)
        r = await self.tool("file_edit", path="notes/a.txt", old="two", new="2", replace_all=True)
        self.assertIn("2 replacements", r.text)
        self.assertEqual((self.home / "notes/a.txt").read_text(), "one\n2\n3\n2\n")
        r = await self.tool("file_list", path="notes")
        self.assertIn("a.txt", r.text)
        r = await self.tool("file_list")
        self.assertIn("notes/", r.text)
        r = await self.tool("file_list", path="missing")
        self.assertFalse(r.ok)

    async def test_a_write_without_a_card_looks_where_the_path_leads(self):
        (self.home / ".config/autostart").mkdir(parents=True)
        (self.home / "link").symlink_to(self.home / ".config")
        (self.home / "start").symlink_to(self.home / ".profile")
        (self.home / ".bashrc").write_text("old")
        for path in ("link/a", "start", "~/.bashrc", "bin/ls", "/etc/x", str(self.home / "link/autostart/b")):
            r = await self.tool("file_write", path=path, content="x", plain_only=True)
            self.assertFalse(r.ok, path)
            self.assertIn("full path", r.text)
        r = await self.tool("file_edit", path=".bashrc", old="old", new="x", plain_only=True)
        self.assertFalse(r.ok)
        await self.tool("shell_exec", command="cd .config/autostart")
        r = await self.tool("file_write", path="x.desktop", content="x", plain_only=True)
        self.assertFalse(r.ok)
        self.assertIn(os.path.realpath(self.home / ".config/autostart/x.desktop"), r.text)
        self.assertEqual(list((self.home / ".config/autostart").iterdir()), [])
        self.assertEqual((self.home / ".bashrc").read_text(), "old")
        r = await self.tool("file_write", path="~/notes/a.txt", content="old", plain_only=True)
        self.assertTrue(r.ok, r.text)
        r = await self.tool("file_edit", path="~/notes/a.txt", old="old", new="new", plain_only=True)
        self.assertTrue(r.ok, r.text)
        r = await self.tool("file_write", path="x.desktop", content="x")       # after a card
        self.assertTrue(r.ok, r.text)

    async def test_binary_and_errors(self):
        (self.home / "bin.dat").write_bytes(b"\x00\x01\x02" * 100)
        r = await self.tool("file_read", path="bin.dat")
        self.assertFalse(r.ok)
        self.assertIn("binary", r.text)
        r = await self.tool("file_read", path="nope.txt")
        self.assertFalse(r.ok)
        r = await self.tool("file_read", path=str(self.home))
        self.assertFalse(r.ok)
        r = await self.tool("file_read")
        self.assertFalse(r.ok)
        self.assertIn("missing required", r.text)
        (self.home / "empty").write_text("")
        r = await self.tool("file_read", path="~/empty")
        self.assertIn("empty", r.text)

    async def test_edit_keeps_mode(self):
        p = self.home / "run.sh"
        p.write_text("#!/bin/sh\necho a\n")
        os.chmod(p, 0o750)
        r = await self.tool("file_edit", path=str(p), old="echo a", new="echo b")
        self.assertTrue(r.ok, r.text)
        self.assertEqual(p.stat().st_mode & 0o777, 0o750)

    def test_confine(self):
        home = self.home
        (home / "d").mkdir()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret").write_text("s")
        os.symlink(outside, home / "link")
        self.assertEqual(confine_to_home(home, None), home)
        self.assertEqual(confine_to_home(home, "d"), home / "d")
        self.assertEqual(confine_to_home(home, "~/d"), home / "d")
        self.assertEqual(confine_to_home(home, str(home / "d" / "new.txt")), home / "d" / "new.txt")
        for bad in ("..", "../outside", "/etc/passwd", "link/secret", "d/../../outside", str(outside)):
            with self.assertRaises(PathOutsideHome, msg=bad):
                confine_to_home(home, bad)


class DispatchTests(Base):
    async def test_unknown_and_bad_args(self):
        r = await self.runner.run("x", "nope_tool", {})
        self.assertFalse(r.ok)
        self.assertIn("Unknown tool", r.text)
        r = await self.runner.run("x", "shell_exec", "not a dict")
        self.assertFalse(r.ok)
        r = await self.runner.run("x", "shell_exec", {"command": "echo 1", "timeout_s": "abc"})
        self.assertFalse(r.ok)

    def test_coerce(self):
        self.assertEqual(coerce_args("shell_exec", {"command": "x", "timeout_s": "30", "junk": 1}),
                         {"command": "x", "timeout_s": 30})
        self.assertEqual(coerce_args("browser_click", {"ref": "12"}), {"ref": 12})
        self.assertEqual(coerce_args("browser_click", {"ref": 12.0}), {"ref": 12})
        self.assertEqual(coerce_args("file_edit", {"path": "p", "old": "a", "new": "b", "replace_all": "true"})["replace_all"], True)
        self.assertEqual(coerce_args("browser_tabs", {"action": "LIST"}), {"action": "list"})
        with self.assertRaises(ToolError):
            coerce_args("browser_tabs", {"action": "explode"})
        with self.assertRaises(ToolError):
            coerce_args("desktop_click", {"x": 1})

    async def test_missing_binaries_degrade(self):
        # no display / no browser configured: clear error text, never an exception
        for name, args in (("desktop_screenshot", {}), ("desktop_click", {"x": 1, "y": 2}),
                           ("desktop_type", {"text": "a"}), ("desktop_key", {"keys": "ctrl+l"}),
                           ("desktop_windows", {}), ("desktop_launch", {"command": "true"})):
            r = await self.runner.run("x", name, args)
            self.assertFalse(r.ok, name)
            self.assertIn("display", r.text.lower(), name)
        self.cfg.display = ":99"
        old_path = os.environ["PATH"]
        os.environ["PATH"] = str(self.base)        # nothing installed
        try:
            r = await self.runner.run("x", "desktop_click", {"x": 1, "y": 2})
            self.assertIn("xdotool", r.text)
            self.assertIn("not installed", r.text)
            r = await self.runner.run("x", "desktop_screenshot", {})
            self.assertIn("imagemagick", r.text)
            r = await self.runner.run("x", "desktop_windows", {})
            self.assertIn("wmctrl", r.text)
            r = await self.runner.run("x", "browser_navigate", {"url": "example.com"})
            self.assertFalse(r.ok)
            self.assertIn("No browser is installed", r.text)
        finally:
            os.environ["PATH"] = old_path

    def test_cap_text(self):
        self.assertEqual(cap_text("abc"), "abc")
        long = "H" * 20000 + "T" * 20000
        capped = cap_text(long)
        self.assertLess(len(capped), TEXT_CAP + 100)
        self.assertTrue(capped.startswith("H") and capped.endswith("T"))
        self.assertIn("characters cut", capped)


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        self.cfg = make_config(self.base)
        self.stop = asyncio.Event()
        self.server = asyncio.create_task(serve(self.cfg, self.stop))
        for _ in range(100):
            if self.cfg.socket_path.exists():
                break
            await asyncio.sleep(0.02)
        self.http = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(self.cfg.socket_path)))

    async def asyncTearDown(self):
        await self.http.close()
        self.stop.set()
        await asyncio.wait_for(self.server, 10)
        shutil.rmtree(self.base, ignore_errors=True)

    async def call(self, name, args, call_id="c1"):
        async with self.http.post("http://programd/v1/tool", json={"call_id": call_id, "name": name, "args": args}) as r:
            self.assertEqual(r.status, 200)
            return await r.json()

    async def test_where_paths_lead(self):
        async with self.http.post("http://programd/v1/paths", json={"paths": ["a", "~"]}) as r:
            data = await r.json()
        self.assertEqual([p["real"] for p in data["paths"]], [str(self.cfg.home / "a"), str(self.cfg.home)])
        for bad in ({}, {"paths": "a"}, {"paths": [1]}, {"paths": [""]}, {"paths": ["a\x00"]}, {"paths": ["a"] * 201}):
            async with self.http.post("http://programd/v1/paths", json=bad) as r:
                self.assertEqual(r.status, 400, bad)

    async def test_health_and_socket_mode(self):
        async with self.http.get("http://programd/v1/health") as r:
            data = await r.json()
        self.assertEqual(data, {"ok": True, "slug": "testprogram", "display": "", "browser": "down",
                                "browser_sandbox": "unknown"})
        self.assertEqual(self.cfg.socket_path.stat().st_mode & 0o777, 0o660)

    async def test_tool_roundtrip(self):
        data = await self.call("shell_exec", {"command": "echo over-http"})
        self.assertEqual(set(data), {"ok", "text", "images", "meta"})
        self.assertTrue(data["ok"])
        self.assertIn("over-http", data["text"])
        data = await self.call("nope", {})
        self.assertFalse(data["ok"])
        data = await self.call("shell_exec", '{"command": "echo from-string"}')
        self.assertIn("from-string", data["text"])
        async with self.http.post("http://programd/v1/tool", data=b"not json") as r:
            self.assertEqual(r.status, 400)
            self.assertIn("error", await r.json())

    async def test_cancel_over_http(self):
        task = asyncio.create_task(self.call("shell_exec", {"command": "sleep 30"}, call_id="long"))
        await asyncio.sleep(0.5)
        async with self.http.post("http://programd/v1/cancel", json={"call_id": "long"}) as r:
            self.assertEqual((await r.json())["cancelled"], True)
        data = await asyncio.wait_for(task, 8)
        self.assertFalse(data["ok"])
        async with self.http.post("http://programd/v1/cancel", json={"call_id": "unknown"}) as r:
            self.assertEqual((await r.json())["cancelled"], False)

    async def test_files_endpoints(self):
        home = self.cfg.home
        (home / "docs").mkdir()
        (home / "docs" / "r.txt").write_text("report")
        async with self.http.get("http://programd/v1/files") as r:
            data = await r.json()
        self.assertEqual(data["path"], str(home))
        names = {e["name"]: e for e in data["entries"]}
        self.assertEqual(names["docs"]["type"], "dir")
        async with self.http.get("http://programd/v1/files", params={"path": "docs"}) as r:
            data = await r.json()
        self.assertEqual(data["entries"][0]["name"], "r.txt")
        self.assertEqual(data["entries"][0]["size"], 6)
        self.assertEqual(set(data["entries"][0]), {"name", "type", "size", "mtime"})
        async with self.http.get("http://programd/v1/file", params={"path": "docs/r.txt"}) as r:
            self.assertEqual(await r.read(), b"report")
        # upload: bare name -> inbox
        async with self.http.put("http://programd/v1/file", params={"path": "up.bin"}, data=b"\x00\x01payload") as r:
            self.assertEqual(r.status, 200, await r.text())
            data = await r.json()
        self.assertEqual(Path(data["path"]), self.cfg.inbox_dir / "up.bin")
        self.assertEqual((self.cfg.inbox_dir / "up.bin").read_bytes(), b"\x00\x01payload")
        async with self.http.put("http://programd/v1/file", params={"path": "docs/new/deep.txt"}, data=b"d") as r:
            self.assertEqual(r.status, 200)
        self.assertEqual((home / "docs/new/deep.txt").read_text(), "d")
        # confinement
        outside = self.base / "outside.txt"
        outside.write_text("secret")
        os.symlink(self.base, home / "esc")
        for path in ("../outside.txt", str(outside), "esc/outside.txt", "/etc/hosts"):
            async with self.http.get("http://programd/v1/file", params={"path": path}) as r:
                self.assertEqual(r.status, 403, path)
            async with self.http.put("http://programd/v1/file", params={"path": path}, data=b"x") as r:
                self.assertEqual(r.status, 403, path)
        async with self.http.get("http://programd/v1/files", params={"path": ".."}) as r:
            self.assertEqual(r.status, 403)
        self.assertEqual(outside.read_text(), "secret")
        async with self.http.get("http://programd/v1/file", params={"path": "missing.txt"}) as r:
            self.assertEqual(r.status, 404)
            self.assertIn("error", await r.json())

    async def test_screenshot_unavailable(self):
        async with self.http.get("http://programd/v1/screenshot", params={"max_width": "320"}) as r:
            self.assertEqual(r.status, 503)
            self.assertIn("error", await r.json())
        async with self.http.get("http://programd/v1/nothing") as r:
            self.assertEqual(r.status, 404)
            self.assertIn("error", json.loads(await r.text()))


if __name__ == "__main__":
    unittest.main()
