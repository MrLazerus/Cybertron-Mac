"""The coding agent's hands in programd: the network cut-off (offline.py) and the operations of /v1/code (code.py)."""

import asyncio
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import aiohttp

from cybertron_programd import code, offline
from cybertron_programd.code import CodeTools
from cybertron_programd.server import serve
from test_programd_tools import make_config

LINUX = sys.platform.startswith("linux")
ALLOW, ERRNO = 0x7FFF0000, 0x00050000


def run_filter(program, arch, number, arg0=0, arg1=0):
    """What the kernel does with the filter, for one system call."""
    data = struct.pack("<IIQ6Q", number, arch, 0, arg0, arg1, 0, 0, 0, 0)
    acc = at = 0
    for _ in range(1000):
        op, yes, no, k = program[at]
        at += 1
        if op == 0x20:
            acc = struct.unpack_from("<I", data, k)[0]
        elif op == 0x15:
            at += yes if acc == k else no
        elif op == 0x35:
            at += yes if acc >= k else no
        elif op == 0x54:
            acc &= k
        elif op == 0x06:
            return k
        else:
            raise AssertionError("unknown instruction %#x" % op)
    raise AssertionError("the filter does not end")


class FilterTests(unittest.TestCase):
    NUMBERS = {     # socket, socketpair, ptrace, process_vm_writev, pidfd_getfd, and some that everything needs
        "x86_64": (41, 53, (101, 311, 438), (0, 1, 2, 42, 56, 57, 59, 231, 257)),
        "aarch64": (198, 199, (117, 271, 438), (56, 63, 64, 93, 203, 220, 221)),
    }

    def test_only_netlink_sockets(self):
        for machine, (sock, pair, refused, fine) in self.NUMBERS.items():
            program, arch = offline.build_filter(machine), offline.ARCHES[machine][0]
            with self.subTest(machine):
                for family in range(64):
                    got = run_filter(program, arch, sock, family)
                    self.assertEqual(got, ALLOW if family == 16 else ERRNO | 101, family)
                for family, kind, good in ((1, 1, True), (1, 5, True), (1, 1 | 0o2000000, True), (1, 2, False), (1, 3, False),
                                           (1, 2 | 0o4000, False), (2, 1, False), (16, 3, False)):
                    self.assertEqual(run_filter(program, arch, pair, family, kind), ALLOW if good else ERRNO | 1, (family, kind))
                for number in fine:
                    self.assertEqual(run_filter(program, arch, number, 2), ALLOW, number)
                for number in refused:
                    self.assertEqual(run_filter(program, arch, number), ERRNO | 1)
                self.assertEqual(run_filter(program, arch, 425), ERRNO | 38)        # io_uring_setup

    def test_other_architectures(self):
        for machine in self.NUMBERS:
            program = offline.build_filter(machine)
            for arch in (0x40000003, 0x40000028, 0, offline.ARCHES["x86_64" if machine == "aarch64" else "aarch64"][0]):
                self.assertEqual(run_filter(program, arch, 1), ERRNO | 1)
        x32 = offline.build_filter("x86_64")
        for number in (0x40000000, 0x40000029, 0xFFFFFFFF):
            self.assertEqual(run_filter(x32, offline.ARCHES["x86_64"][0], number, 2), ERRNO | 1)

    def test_jumps_stay_inside(self):
        for machine in self.NUMBERS:
            program = offline.build_filter(machine)
            self.assertEqual(program[-1][0], 0x06)
            for at, (op, yes, no, _) in enumerate(program):
                if op in (0x15, 0x35):
                    self.assertLess(at + 1 + max(yes, no), len(program))

    def test_nothing_runs_without_the_filter(self):
        marker = Path(tempfile.mkdtemp(prefix="ct")) / "ran"
        self.addCleanup(shutil.rmtree, marker.parent, True)
        for name in ("install", "verify"):
            with mock.patch.object(offline, name, side_effect=OSError("no")), mock.patch.object(os, "execv") as execv, \
                    mock.patch.object(offline, "_prctl", return_value=0), \
                    mock.patch.object(offline, "_contain"), mock.patch.object(sys, "stderr"), \
                    mock.patch.object(offline.platform, "machine", return_value="x86_64"), mock.patch.object(sys, "platform", "linux"):
                self.assertEqual(offline.main(["--", "/bin/sh", "-c", "touch %s" % marker]), offline.FAILED)
                execv.assert_not_called()
        self.assertFalse(marker.exists())

    def test_without_landlock_nothing_runs(self):
        with mock.patch.object(offline, "_contain", side_effect=OSError("no landlock")), mock.patch.object(os, "execv") as execv, \
                mock.patch.object(offline, "_prctl", return_value=0), mock.patch.object(offline, "verify"), mock.patch.object(sys, "stderr"), \
                mock.patch.object(offline.platform, "machine", return_value="x86_64"), mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(offline.main(["--", "/bin/true"]), offline.FAILED)
            execv.assert_not_called()

    def test_whether_other_processes_are_shut_off(self):
        """Both answers a kernel may give count, and only when it gave another one before."""
        def refused(*args, **more):
            raise PermissionError(1, "no")
        with mock.patch.object(offline, "_prctl", return_value=1), mock.patch.object(offline.socket, "socket", side_effect=OSError(101, "no")), \
                mock.patch.object(offline.socket, "socketpair", refused):
            for error in (PermissionError(13, "no"), FileNotFoundError(2, "no")):
                with mock.patch.object(os, "readlink", side_effect=error):
                    offline.verify()
                    with self.assertRaisesRegex(OSError, "cannot be checked"):
                        offline._contain()
            with mock.patch.object(os, "readlink", return_value="/usr/bin/python3"), self.assertRaisesRegex(OSError, "still open"):
                offline.verify()

    def test_a_socket_that_works_is_noticed(self):
        with mock.patch.object(offline, "_prctl", return_value=1):
            with self.assertRaises(OSError):
                offline.verify()            # this process has no filter

    @unittest.skipIf(LINUX, "only where the filter does not exist")
    def test_other_systems_refuse(self):
        out = subprocess.run([sys.executable, "-I", "-S", str(code.OFFLINE), "--", "/bin/echo", "ran"], capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout), (offline.FAILED, ""))
        self.assertIn("cannot be cut off", out.stderr)

    @unittest.skipUnless(LINUX, "the filter needs a Linux kernel")
    def test_in_the_kernel(self):
        folder = tempfile.mkdtemp(prefix="ct")
        self.addCleanup(shutil.rmtree, folder, True)

        def under(script):
            return subprocess.run([sys.executable, "-I", "-S", str(code.OFFLINE), "--", sys.executable, "-c", script],
                                  capture_output=True, text=True, timeout=60, cwd=folder, env={**os.environ, "OUTSIDE": str(os.getpid())})
        out = under("import socket, os, subprocess\n"
                    "for f in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):\n"
                    "    try: socket.socket(f); print('OPEN')\n"
                    "    except OSError as e: print(e.errno)\n"
                    "a, b = socket.socketpair(); a.send(b'x'); print(b.recv(1))\n"
                    "print(subprocess.run(['sh', '-c', 'echo child'], capture_output=True, text=True).stdout.strip())\n"
                    "for what in ('fd/0', 'mem', 'environ'):\n"
                    "    try: open('/proc/%s/%s' % (os.environ['OUTSIDE'], what), 'rb').close(); print('OPEN')\n"
                    "    except (PermissionError, FileNotFoundError): print('shut')\n"
                    "open('m', 'w').close(); os.mkdir('d'); os.rename('m', 'd/m'); print(os.listdir('d'))\n"
                    "print(open('/proc/self/status').read().split('NoNewPrivs:')[1].split()[0])\n")
        self.assertEqual(out.stdout.split("\n")[:10], ["101", "101", "101", "b'x'", "child", "shut", "shut", "shut", "['m']", "1"], out.stderr)


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.cfg = make_config(self.base)
        self.cfg.ensure_dirs()
        self.home = self.cfg.home
        self.code = CodeTools(self.cfg)
        (self.home / "app").mkdir()

    async def asyncTearDown(self):
        await self.code.close()

    async def do(self, op, **args):
        return await self.code.run("c1", op, {"folder": "app", **args})


class FileTests(Base):
    async def test_write_edit_and_what_changed(self):
        out = await self.do("write", path="src/a.py", content="x = 1\n")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["changes"], [{"path": "app/src/a.py", "before": None, "after": "x = 1\n", "existed": False, "exists": True}])
        out = await self.do("edit", path="src/a.py", old="1", new="2")
        self.assertEqual((out["changes"][0]["before"], out["changes"][0]["after"]), ("x = 1\n", "x = 2\n"))
        out = await self.do("edit", path="src/a.py", old="zz", new="2")
        self.assertEqual((out["ok"], out["changes"]), (False, []))
        self.assertIn("x = 2", (await self.do("read", path="src/a.py"))["text"])
        self.assertIn("src/", (await self.do("list"))["text"])

    async def test_nothing_outside_the_home_folder(self):
        outside = self.base / "secret.txt"
        outside.write_text("secret")
        (self.home / "app" / "link").symlink_to(outside)
        (self.home / "app" / "up").symlink_to(self.base)
        for path in ("../../secret.txt", str(outside), "link", "up/secret.txt", "/etc/passwd", "~/../secret.txt"):
            for op, more in (("read", {}), ("write", {"content": "x"}), ("edit", {"old": "s", "new": "x"}), ("where", {}),
                             ("grep", {"pattern": "s"}), ("glob", {"pattern": "*"}), ("list", {})):
                out = await self.do(op, path=path, **more)
                self.assertFalse(out["ok"], (op, path))
                self.assertIn("outside", out["text"])
        for folder in ("..", "/", "app/up"):
            for op, more in (("exec", {"command": "true", "network": True}), ("folder", {}), ("read", {"path": "secret.txt"})):
                self.assertFalse((await self.code.run("c", op, {"folder": folder, **more}))["ok"])
        self.assertEqual(outside.read_text(), "secret")

    async def test_where_follows_links(self):
        (self.home / ".ssh").mkdir()
        (self.home / "app" / "keys").symlink_to(self.home / ".ssh")
        self.assertEqual((await self.do("where", path="keys/config"))["meta"], {"path": ".ssh/config", "exists": False, "folder": "app"})

    async def test_search(self):
        app = self.home / "app"
        (app / "node_modules").mkdir()
        (app / "node_modules" / "x.js").write_text("needle\n")
        (app / "a.js").write_text("one\nneedle: 1\n")
        (app / "b.py").write_text("needle\n")
        (app / "bin").write_bytes(b"\0needle\n")
        self.assertEqual(sorted((await self.do("grep", pattern="need(le)+"))["text"].split("\n")), ["a.js:2:needle: 1", "b.py:1:needle"])
        self.assertEqual((await self.do("grep", pattern="needle", include="*.py"))["text"], "b.py:1:needle")
        self.assertEqual((await self.do("grep", pattern="needle", path="a.js"))["text"], "a.js:2:needle: 1")
        self.assertEqual((await self.do("grep", pattern="nothing"))["text"], "No matches.")
        self.assertEqual((await self.do("grep", pattern="-e"))["text"], "No matches.")
        self.assertFalse((await self.do("grep", pattern="("))["ok"])
        self.assertEqual((await self.do("glob", pattern="**/*.js"))["text"], "a.js")
        rules = [["*", False], ["app/b*", True]]
        self.assertNotIn("b.py", (await self.do("grep", pattern="needle", read_rules=rules))["text"])
        self.assertNotIn("b.py", (await self.do("glob", pattern="*", read_rules=rules))["text"])

    async def test_bad_calls_are_answers(self):
        for op, args in (("nope", {}), ("__class__", {}), (None, {}), ("read", {}), ("read", {"path": 5}), ("read", {"path": "a", "offset": "x"}),
                         ("write", {"path": "a", "content": 5}), ("exec", {}), ("exec", {"command": 5}), ("glob", {"pattern": ""})):
            out = await self.code.run("c", op, args)
            self.assertFalse(out["ok"], (op, args))
            self.assertTrue(out["text"])
        self.assertFalse((await self.code.run("c", "read", "text"))["ok"])

    async def test_large_answers_lose_texts_not_files(self):
        with mock.patch.object(code, "REPLY_TEXT_CHARS", 10):
            out = await self.do("write", path="a", content="x" * 11)
        self.assertEqual((out["changes"][0]["path"], out["changes"][0]["after"]), ("app/a", None))


class CommandTests(Base):
    async def test_without_a_cut_off_nothing_runs(self):
        self.code._can_cut = False
        with mock.patch.object(code, "OFFLINE", self.base / "missing.py"):
            out = await self.do("exec", command="touch ran")
        self.assertFalse(out["ok"])
        self.assertIn("could not be cut off", out["text"])
        self.assertFalse((self.home / "app" / "ran").exists())

    async def test_offline_is_the_default_and_network_has_to_be_true(self):
        self.code._can_cut = True
        seen = []

        async def shell_exec(self_, call_id, command, timeout, cwd):
            seen.append((self_.offline, self_._argv("X")))
            return code.ToolResult()
        with mock.patch.object(code.CodeShell, "exec", shell_exec):
            for network in (None, False, "true", 1, True):
                await self.do("exec", command="true", network=network)
        self.assertEqual([s[0] for s in seen], [True, True, True, True, False])
        self.assertEqual(seen[0][1], [sys.executable, "-I", "-S", str(code.OFFLINE), "--", "/bin/bash", "-lc", "X"])
        self.assertEqual(seen[-1][1], ["/bin/bash", "-lc", "X"])

    async def test_command_changes_and_folder(self):
        app = self.home / "app"
        (app / "old.txt").write_text("old\n")
        (app / "gone.txt").write_text("gone\n")
        (app / ".git").mkdir()
        out = await self.do("exec", command="pwd; echo new > old.txt; rm gone.txt; echo 1 > made; echo 1 > .git/x; cd /", network=True)
        self.assertIn(str(app), out["text"])
        self.assertEqual({c["path"]: (c["before"], c["after"]) for c in out["changes"]}, {
            "app/old.txt": ("old\n", "new\n"), "app/gone.txt": ("gone\n", None), "app/made": (None, "1\n")})
        self.assertIn(str(app), (await self.do("exec", command="pwd", network=True))["text"])
        self.assertEqual((await self.do("exec", command="exit 3", network=True))["meta"]["exit_code"], 3)

    async def test_cancel(self):
        task = asyncio.create_task(self.code.run("long", "exec", {"command": "echo x > a; sleep 60", "network": True}))
        for _ in range(200):
            await asyncio.sleep(0.02)
            if (self.home / "a").exists():
                break
        self.assertTrue(await self.code.cancel("long"))
        out = await asyncio.wait_for(task, 10)
        self.assertEqual((out["ok"], [c["path"] for c in out["changes"]]), (False, ["a"]))
        self.assertFalse(await self.code.cancel("long"))

    async def test_stopped_before_it_began_means_never(self):
        began, go_on = threading.Event(), threading.Event()
        real = self.code._snapshot

        def slow(folder, stop=None):
            began.set()
            go_on.wait(10)
            return real(folder, stop)
        for ending in ("cancel", "close"):
            began.clear()
            go_on.clear()
            with self.subTest(ending), mock.patch.object(self.code, "_snapshot", slow):
                task = asyncio.create_task(self.code.run("x", "exec", {"command": "touch ran", "network": True}))
                while not began.is_set():
                    await asyncio.sleep(0.01)
                stopping = asyncio.create_task(self.code.cancel("x") if ending == "cancel" else self.code.close())
                await asyncio.sleep(0.05)
                go_on.set()
                out = await asyncio.wait_for(task, 10)
                await asyncio.wait_for(stopping, 10)
                self.assertEqual((out["ok"], out["text"]), (False, code.STOPPED))
                self.assertFalse((self.home / "ran").exists())

    async def test_a_stop_that_overtakes_its_command(self):
        self.assertFalse(await self.code.cancel("code-1-a"))
        out = await self.code.run("code-1-a", "exec", {"command": "touch ran", "network": True})
        self.assertEqual((out["ok"], out["text"], (self.home / "ran").exists()), (False, code.STOPPED, False))
        for n in range(500):
            await self.code.cancel("code-2-%d" % n)
        self.assertEqual(len(self.code._early), code.EARLY_CANCELS)

    async def test_a_path_that_moved_after_it_was_checked(self):
        (self.home / "app" / "notes").write_text("a")
        (self.home / ".bashrc").write_text("a")
        good = await self.do("edit", path="notes", old="a", new="b", expected="app/notes")
        self.assertTrue(good["ok"], good["text"])
        (self.home / "app" / "notes").unlink()
        (self.home / "app" / "notes").symlink_to(self.home / ".bashrc")
        for op, args in (("edit", {"old": "a", "new": "c"}), ("write", {"content": "c"}), ("read", {})):
            out = await self.do(op, path="notes", expected="app/notes", **args)
            self.assertFalse(out["ok"])
            self.assertIn("somewhere else", out["text"])
        self.assertEqual((self.home / ".bashrc").read_text(), "a")

    async def test_the_folder_as_it_really_is(self):
        (self.home / "named").symlink_to(self.home / "app")
        out = await self.code.run("c1", "where", {"path": "x", "folder": "named"})
        self.assertEqual((out["meta"]["path"], out["meta"]["folder"]), ("app/x", "app"))

    async def test_changes_are_not_read_through_links(self):
        secret = self.base / "secret.env"
        secret.write_text("KEY=1")
        (self.home / "app" / "config").write_text("a")
        (self.home / "app" / "sub").mkdir()
        (self.home / "app" / "sub" / "secret.env").write_text("b")
        out = await self.do("exec", command=f"rm config; ln -s {secret} config; rm -r sub; ln -s {self.base} sub", network=True)
        self.assertEqual({c["path"] for c in out["changes"]}, {"app/config", "app/sub/secret.env"})
        self.assertNotIn("KEY=1", str(out["changes"]))

    async def test_walks_are_bounded(self):
        for n in range(30):
            (self.home / "app" / ("d%d" % n)).mkdir()
        with mock.patch.object(code, "DIFF_FILES", 10):
            self.assertIsNone(self.code._snapshot(self.home / "app"))
            self.assertTrue((await self.do("exec", command="true", network=True))["ok"])
        with mock.patch.object(code, "SEARCH_SECONDS", -1):
            self.assertIn("not everything was searched", (await self.do("glob", pattern="*"))["text"])

    @unittest.skipUnless(LINUX, "the filter needs a Linux kernel")
    async def test_really_offline(self):
        self.assertTrue((await self.do("probe"))["meta"]["offline"])
        out = await self.do("exec", command="exec 3<>/dev/tcp/127.0.0.1/1 && echo OPEN; echo done > f; cat f")
        self.assertNotIn("OPEN", out["text"])
        self.assertIn("unreachable", out["text"])
        self.assertIn("done", out["text"])

    @unittest.skipIf(LINUX, "only where the filter does not exist")
    async def test_probe_elsewhere(self):
        self.assertFalse((await self.do("probe"))["meta"]["offline"])


class RouteTests(Base):
    async def test_route_and_cancel(self):
        stop = asyncio.Event()
        server = asyncio.create_task(serve(self.cfg, stop))
        for _ in range(200):
            if self.cfg.socket_path.exists():
                break
            await asyncio.sleep(0.02)
        try:
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(self.cfg.socket_path))) as session:
                async def post(path, body):
                    async with session.post("http://p" + path, json=body) as resp:
                        return await resp.json()
                out = await post("/v1/code", {"op": "write", "call_id": "1", "args": {"path": "a", "content": "b"}})
                self.assertEqual(out["changes"][0]["path"], "a")
                task = asyncio.create_task(post("/v1/code", {"op": "exec", "call_id": "2", "args": {"command": "sleep 60", "network": True}}))
                done = {"cancelled": False}
                for _ in range(200):
                    await asyncio.sleep(0.05)
                    done = await post("/v1/cancel", {"call_id": "2"})
                    if done["cancelled"]:
                        break
                self.assertTrue(done["cancelled"])
                self.assertFalse((await asyncio.wait_for(task, 10))["ok"])
        finally:
            stop.set()
            await asyncio.wait_for(server, 20)
