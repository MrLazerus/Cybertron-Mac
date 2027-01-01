"""programd POST /v1/clipboard with a stand-in xclip on PATH: argv, stdin, lifetime, inbox copy."""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_programd_tools as T  # noqa: E402

import aiohttp  # noqa: E402
from cybertron_common.clipboard import MAX_TEXT_BYTES  # noqa: E402
from cybertron_programd import clipboard as C  # noqa: E402
from cybertron_programd.server import serve  # noqa: E402
from test_pictures import JPEG, SVG, padded_png  # noqa: E402

# Like xclip: reads all of stdin, then forks; the child keeps stderr open and stays.
STUB = """
import json, os, sys, time
base = os.environ["HOME"] + "/../"
data = sys.stdin.buffer.read()
if os.path.exists(base + "fail"):
    sys.exit("Error: Can't open display")
open(base + "stdin", "wb").write(data)
pid = os.fork()
if pid:
    json.dump({"argv": sys.argv[1:], "display": os.environ.get("DISPLAY"), "secret": "CY_SECRET" in os.environ,
               "leader": os.getpid() == os.getsid(0), "child": pid}, open(base + "call", "w"))
    os._exit(0)
time.sleep(60)
"""


class ClipboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(os.path.realpath(tempfile.mkdtemp(prefix="ct")))
        self.bin = self.base / "bin"
        self.bin.mkdir()
        (self.base / "stub.py").write_text(STUB)
        # (not as a "#!" line: that cannot hold an interpreter path with spaces)
        (self.bin / "xclip").write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, self.base / "stub.py"))
        (self.bin / "xclip").chmod(0o755)
        self.cfg = T.make_config(self.base)
        self.cfg.display = ":77"
        patch = mock.patch.dict(os.environ, {"PATH": str(self.bin)})
        patch.start()
        self.addCleanup(patch.stop)
        self.children = []
        self.stop = asyncio.Event()
        self.server = asyncio.create_task(serve(self.cfg, self.stop))
        for _ in range(200):
            if self.cfg.socket_path.exists():
                break
            await asyncio.sleep(0.02)
        self.http = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(self.cfg.socket_path)))

    async def asyncTearDown(self):
        await self.http.close()
        self.stop.set()
        await asyncio.wait_for(self.server, 10)
        for pid in self.children:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        shutil.rmtree(self.base, ignore_errors=True)

    async def post(self, data, ctype, expect=200):
        async with self.http.post("http://programd/v1/clipboard", data=data, headers={"Content-Type": ctype}) as r:
            body = await r.json()
            self.assertEqual(r.status, expect, body)
            return body

    def call(self):
        call = json.loads((self.base / "call").read_text())
        self.children.append(call["child"])
        return call

    def inbox(self):
        return sorted(self.cfg.inbox_dir.iterdir())

    async def test_text(self):
        text = "a; $(touch x) `id`\n✓".encode()
        # Returning at all shows that the forked process, which keeps stderr, is not waited for.
        out = await asyncio.wait_for(self.post(text, "text/plain; charset=utf-8"), 8)
        self.assertEqual(out, {"ok": True, "size": len(text), "saved_path": None})
        call = self.call()
        self.assertEqual(call["argv"], ["-selection", "clipboard"])
        self.assertEqual((call["display"], call["secret"], call["leader"]), (":77", False, True))
        self.assertEqual((self.base / "stdin").read_bytes(), text)
        self.assertEqual(self.inbox(), [])
        os.kill(call["child"], 0)       # still there, serving the clipboard

    async def test_image_by_content_with_inbox_copy(self):
        out = await self.post(JPEG, "image/png")
        self.assertEqual(self.call()["argv"], ["-selection", "clipboard", "-t", "image/jpeg"])
        self.assertEqual((self.base / "stdin").read_bytes(), JPEG)
        [saved] = self.inbox()
        self.assertEqual((str(saved), saved.read_bytes()), (out["saved_path"], JPEG))
        self.assertRegex(saved.name, r"^paste-\d{8}-\d{6}-[0-9a-f]{6}\.jpg$")

    async def test_near_limit_image_is_not_cut(self):
        big = padded_png(9 * 1024 * 1024)
        self.assertEqual((await self.post(big, "image/png"))["size"], len(big))
        self.call()
        self.assertEqual((self.base / "stdin").read_bytes(), big)

    async def test_refusals(self):
        for data, ctype, status in (
                (SVG, "image/png", 400), (b"", "image/png", 400), (b"", "text/plain", 400),
                (b"a\0b", "text/plain", 400), (b"\xff\xfe", "text/plain", 400), (b"\xed\xa0\x80", "text/plain", 400),
                (b"x" * (MAX_TEXT_BYTES + 1), "text/plain", 413), (padded_png(10 * 1024 * 1024 + 1), "image/png", 413),
                (b"{}", "application/json", 415)):
            await self.post(data, ctype, status)
        self.assertFalse((self.base / "call").exists())
        self.assertEqual(self.inbox(), [])

    async def test_inbox_leading_outside_the_home_gets_no_copy(self):
        outside = self.base / "outside"
        outside.mkdir()
        shutil.rmtree(self.cfg.inbox_dir)
        self.cfg.inbox_dir.symlink_to(outside)
        out = await self.post(JPEG, "image/jpeg")
        self.call()
        self.assertIsNone(out["saved_path"])
        self.assertEqual(list(outside.iterdir()), [])

    async def test_missing_xclip(self):
        (self.bin / "xclip").unlink()
        self.assertIn("xclip is not installed", (await self.post(b"x", "text/plain", 500))["error"])

    async def test_failing_xclip(self):
        (self.base / "fail").touch()
        self.assertIn("Can't open display", (await self.post(JPEG, "image/jpeg", 500))["error"])
        self.assertEqual(self.inbox(), [])

    async def test_no_display(self):
        self.cfg.display = ""
        await self.post(b"x", "text/plain", 503)

    async def test_previous_xclip_is_ended(self):
        await self.post(b"one", "text/plain")
        first = self.call()["child"]
        seen = []

        def pids(pgid):
            seen.append(pgid)
            return [first]
        with mock.patch.object(C, "xclip_pids", pids):
            await self.post(b"two", "text/plain")
        second = self.call()["child"]
        self.assertEqual(len(seen), 1)
        for _ in range(100):
            try:
                os.kill(first, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.02)
        else:
            self.fail("the previous xclip is still running")
        os.kill(second, 0)


class PidTests(unittest.TestCase):
    def test_only_xclip_in_the_group_counts(self):
        with tempfile.TemporaryDirectory() as root:
            for pid, comm, pgrp in ((10, "xclip", 9), (11, "bash", 9), (12, "xclip", 8), (13, "a) S 1 9", 9)):
                Path(root, str(pid)).mkdir()
                Path(root, str(pid), "stat").write_text(f"{pid} ({comm}) S 1 {pgrp} {pgrp} 0 -1")
            Path(root, "14").mkdir()        # gone while looking
            Path(root, "meminfo").touch()
            self.assertEqual(C.xclip_pids(9, root), [10])
            self.assertEqual(C.xclip_pids(99, root), [])
        self.assertEqual(C.xclip_pids(9, "/nonexistent"), [])


if __name__ == "__main__":
    unittest.main()
