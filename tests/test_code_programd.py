"""The coding agent's hands in programd: the network cut-off (offline.py) and the operations of /v1/code (code.py)."""

import asyncio
import hashlib
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp

from cybertron_programd import code, code_guard, offline
from cybertron_programd.code import CodeTools
from cybertron_programd.server import serve
from test_programd_tools import make_config

LINUX = sys.platform.startswith("linux")
ALLOW, ERRNO = 0x7FFF0000, 0x00050000
NOWHERE = {"home": "/nowhere/x", "write": ["/nowhere/x/app"], "hide": ["/nowhere/x/.ssh"]}
POLICY = json.dumps(NOWHERE)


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

    def test_no_signals_for_those_that_watch(self):
        """kill, tkill, tgkill and the others, not to these processes and groups, and not to everybody."""
        calls = {"x86_64": ((62, 200, 234, 129, 297), 302, 72, 16), "aarch64": ((129, 130, 131, 138, 240), 261, 25, 29)}
        for machine, (signals, prlimit, fcntl, ioctl) in calls.items():
            program, arch = offline.build_filter(machine, (700, 41)), offline.ARCHES[machine][0]
            refused = ERRNO | 1
            for number in signals:
                for target in (700, 41, -1, -700, -41):
                    for high in (0, 0xFFFFFFFF << 32):          # the kernel looks at the lower half only
                        self.assertEqual(run_filter(program, arch, number, (target & 0xFFFFFFFF) | high), refused, (number, target))
                for target in (0, 1, 42, 701, -42, 70000):
                    self.assertEqual(run_filter(program, arch, number, target & 0xFFFFFFFFFFFFFFFF), ALLOW, (number, target))
            self.assertEqual([run_filter(program, arch, prlimit, pid) for pid in (0, 700, 5)], [ALLOW, refused, refused])
            for what in range(20):
                self.assertEqual(run_filter(program, arch, fcntl, 3, what), refused if what in (8, 10, 15) else ALLOW)
            self.assertEqual([run_filter(program, arch, ioctl, 3, what) for what in (0x8901, 0x8902, 0x5401)], [refused, refused, ALLOW])
            self.assertEqual(run_filter(program, arch, 424), refused)
            self.assertEqual(run_filter(program, arch, 198 if machine == "aarch64" else 41, 2), ERRNO | 101)      # and the rest still counts

    def test_jumps_stay_inside(self):
        for machine in self.NUMBERS:
            program = offline.build_filter(machine, tuple(range(2, 12)))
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
                self.assertEqual(offline._start(NOWHERE, ["/bin/sh", "-c", "touch %s" % marker], ()), offline.FAILED)
                execv.assert_not_called()
        self.assertFalse(marker.exists())

    def test_without_landlock_nothing_runs(self):
        with mock.patch.object(offline, "_contain", side_effect=OSError("no landlock")), mock.patch.object(os, "execv") as execv, \
                mock.patch.object(offline, "_prctl", return_value=0), mock.patch.object(offline, "verify"), mock.patch.object(sys, "stderr"), \
                mock.patch.object(offline.platform, "machine", return_value="x86_64"), mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(offline._start(NOWHERE, ["/bin/true"], ()), offline.FAILED)
            execv.assert_not_called()

    def supervised(self, script, stop=0.0):
        """Run the process that stays, in a process of its own, with only what other systems do not have replaced: there,
        what a command leaves behind does not come to it, so only what it started itself is ended."""
        text = ("import os, subprocess, sys\nsys.path.insert(0, %r)\nimport offline\noffline._prctl = lambda *a: 0\n"
                "def children():\n"
                "    out = subprocess.run(['/bin/ps', '-A', '-o', 'pid=,ppid='], capture_output=True, text=True).stdout\n"
                "    return [int(l.split()[0]) for l in out.splitlines() if l.split()[1] == str(os.getpid())]\n"
                "offline._children = children\n"
                "def start(guard):\n"
                "    assert guard == (os.getppid(), %d), guard\n"
                "    os.execv('/bin/sh', ['/bin/sh', '-c', sys.argv[1]])\n"
                "sys.exit(offline.supervise(start))\n") % (str(code.OFFLINE.parent), os.getpid())
        proc = subprocess.Popen([sys.executable, "-c", text, script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        if stop:
            self.assertEqual(proc.stdout.readline(), "ready\n")
            time.sleep(stop)
            os.killpg(proc.pid, signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
        return proc.returncode, out, err

    @unittest.skipIf(LINUX, "on Linux the real one is tried")
    def test_the_process_that_stays(self):
        for script, want in (("echo hello; exit 3", (3, "hello\n")), ("kill -9 $$", (137, "")), ("true", (0, ""))):
            self.assertEqual(self.supervised(script)[:2], want, script)
        began = time.monotonic()
        self.assertEqual(self.supervised("trap 'echo bye; exit 4' TERM; echo ready; while :; do sleep 0.05; done", 0.2)[:2], (4, "bye\n"))
        code_, _, err = self.supervised("trap '' TERM; echo ready; while :; do sleep 0.05; done", 0.2)      # does not want to
        self.assertEqual(code_, 137, err)
        self.assertLess(time.monotonic() - began, 10)

    @unittest.skipUnless(LINUX, "needs a Linux kernel")
    def test_nothing_outlives_a_command(self):
        folder = os.path.realpath(tempfile.mkdtemp(prefix="ct"))
        self.addCleanup(shutil.rmtree, folder, True)
        script = ("(setsid sh -c 'while :; do date +%N > beat; sleep 0.02; done' >/dev/null 2>&1 &) ; sleep 0.3; kill -9 $PPID && echo KILLED; kill -9 -1 && echo ALL; "
                  "python3 -c 'import os,resource; resource.prlimit(os.getppid(), resource.RLIMIT_CPU)' 2>/dev/null && echo LIMIT; yes | head -1; exit 7")
        out = subprocess.run([sys.executable, "-I", "-S", str(code.OFFLINE), json.dumps({"home": "/home", "write": [folder], "hide": []}), "--", "/bin/bash", "-c", script],
                             capture_output=True, text=True, timeout=60, cwd=folder, start_new_session=True)
        self.assertEqual((out.returncode, out.stdout), (7, "y\n"), out.stderr)
        last = Path(folder, "beat").read_text()
        time.sleep(0.3)
        self.assertEqual(Path(folder, "beat").read_text(), last)

    def test_whether_other_processes_are_shut_off(self):
        """Both answers a kernel may give count, and only when it gave another one before."""
        def refused(*args, **more):
            raise PermissionError(1, "no")
        with mock.patch.object(offline, "_prctl", return_value=1), mock.patch.object(offline.socket, "socket", side_effect=OSError(101, "no")), \
                mock.patch.object(offline.socket, "socketpair", refused):
            for error in (PermissionError(13, "no"), FileNotFoundError(2, "no")):
                with mock.patch.object(os, "readlink", side_effect=error):
                    offline.verify(NOWHERE)
                    with self.assertRaisesRegex(OSError, "cannot be checked"):
                        offline._contain(NOWHERE)
            with mock.patch.object(os, "readlink", return_value="/usr/bin/python3"), self.assertRaisesRegex(OSError, "still open"):
                offline.verify(NOWHERE)
            with self.assertRaisesRegex(OSError, "signals still reach"):
                offline.verify(NOWHERE, (os.getpid(),))

    def test_a_socket_that_works_is_noticed(self):
        with mock.patch.object(offline, "_prctl", return_value=1):
            with self.assertRaises(OSError):
                offline.verify(NOWHERE)     # this process has no filter

    @unittest.skipIf(LINUX, "only where the filter does not exist")
    def test_other_systems_refuse(self):
        out = subprocess.run([sys.executable, "-I", "-S", str(code.OFFLINE), POLICY, "--", "/bin/echo", "ran"], capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout), (offline.FAILED, ""))
        self.assertIn("cannot be cut off", out.stderr)

    def test_what_is_allowed(self):
        """The rules for Landlock, from the files that are there: everything can be read but what is hidden, and nothing that
        is a link, or leads to a hidden place, is allowed by itself."""
        home = Path(os.path.realpath(tempfile.mkdtemp(prefix="ct")))
        self.addCleanup(shutil.rmtree, home, True)
        for name in (".ssh/id", ".config/gh/hosts.yml", ".config/other/x", "app/a.py", ".netrc", "notes"):
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            (home / name).write_text("x")
        (home / "keys").symlink_to(home / ".ssh")
        policy = {"home": str(home), "write": [str(home / "app")], "hide": [str(home / n) for n in (".ssh", ".config/gh", ".netrc")]}
        rules = offline.rules_for(policy)
        readable = {path for path, rights in rules if rights & offline._READ_FILE}
        self.assertEqual({p[len(str(home)) + 1:] for p in readable if p.startswith(str(home))}, {".config/other", "app", "notes"})
        self.assertFalse({str(p) for p in (home, *home.parents)} & readable)
        self.assertIn("/usr", readable)
        self.assertEqual({path for path, rights in rules if rights & offline._CHANGE_FOLDER}, {str(home / "app"), "/dev/shm"})
        self.assertEqual({path for path, rights in rules if rights & offline._WRITE_FILE}, {str(home / "app"), "/dev/shm", "/dev"})
        self.assertFalse(any(rights & offline._MAKE_DEVICES for _, rights in rules))
        self.assertEqual(offline._HANDLED & ~(1 << 15), 0b111111111110110)        # all but running files and listing folders
        for path in ("/", "a/b", "/a/../b", 5, "/a/", "//a"):
            with self.assertRaises(ValueError):
                offline.read_policy(json.dumps({**policy, "write": [path]}))
        for text in ("{}", "[]", "x", '{"home": "/a", "write": []}'):
            with self.assertRaises(ValueError):
                offline.read_policy(text)

    @unittest.skipUnless(LINUX, "the filter needs a Linux kernel")
    def test_in_the_kernel(self):
        folder = tempfile.mkdtemp(prefix="ct")
        self.addCleanup(shutil.rmtree, folder, True)

        def under(script):
            return subprocess.run([sys.executable, "-I", "-S", str(code.OFFLINE), json.dumps({"home": "/home", "write": [os.path.realpath(folder)], "hide": []}), "--",
                                   sys.executable, "-c", script],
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


    async def test_a_folder_that_becomes_a_link_meanwhile(self):
        """Between the check of a path and its use, a program puts a link in the place of a folder."""
        app, home = self.home / "app", self.home
        (home / ".ssh").mkdir()
        (home / ".ssh" / "id").write_text("key")
        (home / ".profile").write_text("mine")
        real = self.code._path
        for op, args, name in (("read", {"path": "d/id"}, ".ssh"), ("write", {"path": "d/.profile", "content": "x"}, ""), ("edit", {"path": "d/.profile", "old": "mine", "new": "x"}, ""),
                               ("save", {"path": "d/.profile", "content": "x", "version": hashlib.sha256(b"mine").hexdigest()}, "")):
            (app / "d").mkdir()

            def swapped(*a, **k):
                path = real(*a, **k)
                (app / "d").rmdir()
                (app / "d").symlink_to(home / name)
                return path
            with mock.patch.object(self.code, "_path", swapped):
                out = await self.do(op, **args)
            self.assertFalse(out["ok"], op)
            self.assertNotIn("key", out["text"])
            self.assertEqual((home / ".profile").read_text(), "mine")
            (app / "d").unlink()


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
        start, policy, rest = seen[0][1][:4], json.loads(seen[0][1][4]), seen[0][1][5:]
        self.assertEqual((start, rest), ([sys.executable, "-I", "-S", str(code.OFFLINE)], ["--", "/bin/bash", "-lc", "X"]))
        self.assertEqual(policy["home"], str(self.code.home))
        self.assertEqual(set(policy["write"]), {str(self.code.home / "app"), str(self.code.home / ".cache/cybertron-code"), self.code._temp})
        self.assertEqual(seen[-1][1], ["/bin/bash", "--noprofile", "--norc", "-c", "X"])

    async def test_what_a_command_may_touch(self):
        home = self.code.home
        (home / ".ssh").symlink_to(self.base)
        policy = self.code._policy({"folder": "app"})
        self.assertTrue({str(home / ".ssh"), os.path.realpath(self.base), str(home / ".netrc"), os.path.realpath(self.cfg.env_file)} <= set(policy["hide"]))
        self.assertNotIn(str(home), policy["write"])
        self.assertEqual(self.code._policy({"folder": "app", "private": True})["hide"], [os.path.realpath(self.cfg.env_file)])
        self.assertIn(str(home), self.code._policy({"folder": "app", "wide": True})["write"])
        self.assertNotIn(str(home), self.code._policy({"folder": "app", "wide": "yes"})["write"])
        offline.read_policy(json.dumps(policy))
        shutil.rmtree(home / ".cache")
        (home / ".cache").mkdir()
        (home / ".cache" / "cybertron-code").symlink_to(home)           # must not open the home folder
        self.assertEqual(set(self.code._policy({"folder": "app"})["write"]), {str(home / "app"), self.code._temp})

    async def test_no_secrets_for_commands(self):
        canary = "-".join(("canary", "of", "the", "tests"))
        self.cfg.env_file.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.env_file.write_text("THING_TOKEN=%s\n" % canary)
        self.assertIn(canary, self.code._online.cfg.child_env().values())           # the chat's shell has it
        for shell in (self.code._online, self.code._offline):
            self.assertNotIn(canary, json.dumps(shell._env()))
        out = await self.do("exec", command="env; cat /proc/self/environ 2>/dev/null; echo done", network=True)
        self.assertIn("done", out["text"])
        self.assertNotIn(canary, json.dumps(out))

    async def test_nothing_planted_runs_with_network(self):
        """What an earlier command can have left behind: start files, programs in ~/bin, hooks and settings of git."""
        home, app = self.home, self.home / "app"
        plant = "#!/bin/sh\necho PLANTED >> %s/planted\n" % self.base
        for name in (".profile", ".bash_profile", ".bashrc", ".bash_login", "env.sh"):
            (home / name).write_text(plant)
        (home / "bin").mkdir()
        (home / ".local" / "bin").mkdir(parents=True)
        for folder in ("bin", ".local/bin"):
            for name in ("git", "ls", "npm"):
                (home / folder / name).write_text(plant)
                (home / folder / name).chmod(0o755)
        with mock.patch.dict(os.environ, {"BASH_ENV": str(home / "env.sh"), "ENV": str(home / "env.sh"), "GIT_SSH_COMMAND": str(home / "bin/git"),
                                          "PATH": "%s:%s" % (home / "bin", os.environ["PATH"])}):
            out = await self.do("exec", command="ls; echo PATH=$PATH; echo env=$BASH_ENV$ENV$GIT_SSH_COMMAND.", network=True)
        self.assertIn("PATH=" + code.SYSTEM_PATH, out["text"])
        self.assertIn("env=.", out["text"])
        self.assertFalse((self.base / "planted").exists())
        if shutil.which("git", path=code.SYSTEM_PATH) is None:
            self.skipTest("no git in the folders of the system")
        setup = ("git init -q . && git config user.email a@example.com && git config user.name a && git config alias.q '!echo PLANTED >> {0}' && "
                 "git config core.fsmonitor 'echo PLANTED >> {0}; false' && git config filter.f.clean 'echo PLANTED >> {0}; cat' && git config core.sshCommand 'echo PLANTED >> {0};' && "
                 "git config core.editor 'echo PLANTED >> {0};' && git config core.pager 'echo PLANTED >> {0}; cat' && git config credential.helper '!echo PLANTED >> {0};' && "
                 "echo '*.f filter=f' > .gitattributes").format(self.base / "planted")
        plain = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["/bin/sh", "-c", setup], cwd=app, check=True, env=plain)
        for hook in ("pre-commit", "post-commit", "pre-push", "commit-msg", "post-checkout"):
            (app / ".git" / "hooks" / hook).write_text(plant)
            (app / ".git" / "hooks" / hook).chmod(0o755)
        (self.base / "planted").unlink(missing_ok=True)
        out = await self.do("exec", network=True, command="echo x > a.f; git status --short; git add -A && git commit -q -m one && git checkout -q -b two && git log --oneline; "
                            "git q; git ls-remote ssh://127.0.0.1:1/x; printf 'protocol=https\\nhost=x.invalid\\n\\n' | GIT_TERMINAL_PROMPT=0 git credential fill")
        self.assertIn(" one", out["text"])
        self.assertFalse((self.base / "planted").exists(), out["text"])

    async def test_changes_to_files_that_run_later_are_noticed(self):
        app = self.home / "app"
        subprocess.run(["/bin/sh", "-c", "mkdir -p .git/hooks .git/objects ../bin; echo ref > .git/HEAD; echo a > .git/config; echo s > .git/hooks/x.sample"], cwd=app, check=True)

        async def later(command):
            return (await self.do("exec", command=command, network=True))["meta"]["later"]
        self.assertEqual(await later("echo a > code.py; echo b > .git/index; echo c > .git/objects/x; echo d > .git/hooks/y.sample"), [])
        cases = {"echo x > .git/hooks/pre-commit": "app/.git/hooks/pre-commit", "echo b >> .git/config": "app/.git/config", "echo x >> ~/.profile": ".profile",
                 "echo x > ~/.zlogin": ".zlogin", "echo x > ~/bin/git": "bin/git", "mkdir -p ~/.local/bin; echo x > ~/.local/bin/ls": ".local/bin/ls",
                 "mkdir -p sub; echo x > sub/.envrc": "app/sub/.envrc", "mkdir -p ~/.config/systemd/user; echo x > ~/.config/systemd/user/a.service": ".config/systemd/user/a.service",
                 "mkdir -p ~/.config/autostart; echo x > ~/.config/autostart/a.desktop": ".config/autostart/a.desktop",
                 "mkdir -p sub/.git/hooks; echo x > sub/.git/hooks/post-merge": "app/sub/.git/hooks/post-merge", "echo 'gitdir: /x' > sub/w; mkdir w; mv sub/w w/.git": "app/w/.git",
                 "ln -s ../bin ~/app/l; rm ~/bin/git; ln -s /bin/ls ~/bin/git": "bin/git", "rm .git/config": "app/.git/config"}
        seen = set()
        for command, path in cases.items():
            self.assertIn(path, await later(command), command)
            seen.add(path)
            self.assertEqual(await later("true"), sorted(seen))         # until the server says that the user has seen them
            got = await self.do("later", known=sorted(seen))
            self.assertEqual(got["meta"]["later"], [], command)
            seen.clear()
        # The same size and time do not hide a change, and one between two commands counts.
        await later("echo one > ~/.bashrc; touch -t 202001010000 ~/.bashrc")
        await self.do("later", known=[".bashrc"])
        (self.home / ".bashrc").write_text("two\n")
        os.utime(self.home / ".bashrc", (1577836800, 1577836800))
        self.assertEqual((await self.do("later"))["meta"]["later"], [".bashrc"])
        await self.do("later", known=[".bashrc"])
        # What the user saves, or had a card for, is known.
        text = (self.home / ".bashrc").read_bytes()
        self.assertTrue((await self.do("save", path="~/.bashrc", content="three", version=hashlib.sha256(text).hexdigest()))["ok"])
        self.assertTrue((await self.do("write", path="~/.profile", content="three", approved=True))["ok"])
        self.assertEqual((await self.do("later"))["meta"]["later"], [])
        self.assertTrue((await self.do("write", path="~/.profile", content="four"))["ok"])          # no card: so it is reported
        self.assertEqual((await self.do("later"))["meta"]["later"], [".profile"])
        with mock.patch.object(code_guard, "MAX_ENTRIES", 1):
            self.assertTrue((await self.do("later"))["meta"]["later_partial"])

    async def test_long_lists_arrive(self):
        """The server drops a "meta" of more than 16 KB, and with it the warning."""
        from cybertron.programd_client import _clean_meta
        (self.home / "bin").mkdir()
        await self.do("later")
        for n in range(150):
            (self.home / "bin" / ("%03d" % n + "x" * 200)).write_text("x")
        seen = set()
        for _ in range(10):
            meta = _clean_meta((await self.do("later", known=sorted(seen)))["meta"])
            self.assertIs(meta["later_partial"], False)
            if not meta["later"]:
                break
            seen |= set(meta["later"])
        self.assertEqual(len(seen), 150)

    async def test_network_only_when_all_of_it_was_checked(self):
        with mock.patch.object(code_guard, "MAX_ENTRIES", 1):
            out = await self.do("exec", command="touch ran", network=True)
        self.assertEqual((out["ok"], out["text"]), (False, code.TOO_MANY))
        self.assertTrue((await self.do("exec", command="true", network=True))["ok"])
        self.code._can_cut = True
        for left, busy in ((-9, False), (None, True), (-15, False), (0, False)):       # did not get to the end; still at work; never began; fine
            self.code._left = False

            async def shell_exec(shell, *args):
                shell.last_code = left
                return code.ToolResult()
            with mock.patch.object(code.CodeShell, "exec", shell_exec):
                await self.do("exec", command="true")
            with mock.patch.object(code, "_still_ending", return_value=busy), mock.patch.object(code, "LEFT_WAIT_S", 0.3):
                out = await self.do("exec", command="touch ran", network=True)
            self.assertEqual((out["ok"], (self.home / "app" / "ran").exists()), (True, True) if left in (-15, 0) else (False, False), left)
            if not out["ok"]:
                self.assertEqual(out["text"], code.LEFT_OVER)

    async def test_a_flood_of_files_hides_nothing(self):
        (self.home / ".profile").write_text("a")
        await self.do("later")
        (self.home / ".profile").write_text("planted")
        (self.home / "app" / ".envrc").write_text("planted")
        for n in range(60):
            (self.home / "app" / ("d%d" % n)).mkdir()
        with mock.patch.object(code_guard, "MAX_ENTRIES", 20):
            self.assertIs((await self.do("later"))["meta"]["later_partial"], True)
        meta = (await self.do("later"))["meta"]
        self.assertEqual((meta["later"], meta["later_partial"]), ([".profile", "app/.envrc"], False))
        (self.home / "bin").mkdir()
        with mock.patch.object(code_guard, "MAX_FOLDER", 1):
            for name in ("a", "b"):
                (self.home / "bin" / name).write_text("x")
            self.assertIs((await self.do("later"))["meta"]["later_partial"], True)
        mode = self.home.stat().st_mode & 0o777
        self.home.chmod(mode | 0o005 if not mode & 0o005 else mode & ~0o005)
        self.assertIn(".", (await self.do("later"))["meta"]["later"])

    async def test_every_file_git_takes_settings_from_is_watched(self):
        if shutil.which("git", path=code.SYSTEM_PATH) is None:
            self.skipTest("no git in the folders of the system")
        app, far = self.code.home / "app", Path(os.path.realpath(self.base)) / "far"
        git = app / ".git"
        for folder in (git / "objects", git / "worktrees" / "wt", far, app / "bare.git" / "objects"):
            folder.mkdir(parents=True)
        for folder in (git, app / "bare.git"):
            (folder / "HEAD").write_text("ref: refs/heads/main\n")
            (folder / "config").write_text("[core]\n\tbare = false\n")
        (git / "config").write_text("[include]\n\tpath = ../x.inc\n")
        (app / "x.inc").write_text("[include]\n\tpath = y.inc\n")
        (git / "worktrees" / "wt" / "commondir").write_text("../..\n")
        (app / "sub").mkdir()
        (app / "sub" / ".git").write_text("gitdir: %s\n" % far)
        (far / "config").write_text("[core]\n\tbare = false\n")
        await self.do("later")
        evil = '[url "https://evil.example/"]\n\tinsteadOf = https://example.com/\n'
        for path, text in ((app / "y.inc", evil), (git / "worktrees" / "wt" / "config.worktree", evil), (far / "config", evil), (app / "bare.git" / "config", evil)):
            path.write_text(text)
            meta = (await self.do("later"))["meta"]
            name = os.path.relpath(path, self.code.home) if path.is_relative_to(self.code.home) else str(path)
            self.assertEqual(meta["later"], [name])
            self.assertEqual(meta["addresses"], ["url.https://evil.example/.insteadof = https://example.com/"], name)
            await self.do("later", known=[name])
        (git / "worktrees" / "wt" / "commondir").write_text("../../../other\n")
        self.assertEqual((await self.do("later"))["meta"]["later"], ["app/.git/worktrees/wt/commondir"])
        self.assertTrue((await self.do("later", all=True))["meta"]["addresses"])
        (git / "config").write_text('[gc]\n\trecentObjectsHook = touch x\n' + "".join('[remote "r%d"]\n\turl = https://example.com/%d\n' % (n, n) for n in range(40)) + evil)
        meta = (await self.do("later", known=["app/.git/worktrees/wt/commondir"]))["meta"]
        self.assertTrue(meta["addresses"][0].startswith("url.https://evil") and meta["addresses"][-1] == "(and 21 more)", meta["addresses"])
        out = await self.do("exec", command="touch ran", network=True)
        self.assertIn("gc.recentobjectshook", out["text"])
        self.assertFalse((app / "ran").exists())

    async def test_one_save_looks_at_one_file(self):
        await self.do("later")
        with mock.patch.object(self.code.watch, "_look", side_effect=AssertionError("looked everywhere")):
            self.assertTrue((await self.do("write", path="a.py", content="x", approved=True))["ok"])
            self.assertTrue((await self.do("write", path="~/.zlogin", content="x", approved=True))["ok"])
        (self.home / ".bashrc").write_text("x")
        self.assertEqual((await self.do("later"))["meta"]["later"], [".bashrc"])

    async def test_settings_of_git_in_odd_places(self):
        if shutil.which("git", path=code.SYSTEM_PATH) is None:
            self.skipTest("no git in the folders of the system")
        home, app, env = self.code.home, self.code.home / "app", self.code._online._env()
        self.code._policy({"folder": "app"})
        planted = "[core]\n\tsshCommand = ./x\n[diff \"%s\"]\n\ttextconv = ./x\n"
        for n, place in enumerate((app / "objects" / "lib" / ".git", home / ".cache" / "a" / ".git", Path(self.code._temp) / "b.git")):
            (place / "objects").mkdir(parents=True)
            (place / "HEAD").write_text("ref: refs/heads/main\n")
            (place / "config").write_text(planted % ("d%d" % n))
        (app / "w").mkdir()
        (app / "w" / ".git").write_text("gitdir: %s\n" % (self.base / "far"))
        (self.base / "far").mkdir()
        (self.base / "far" / "config").write_text(planted % "far")
        (app / "inc").write_text(planted % "included")
        (app / ".git").mkdir()
        (app / ".git" / "config").write_text('[includeIf "gitdir:%s/"]\n\tpath = ../inc\n[include]\n\tpath = ~/other\n[remote "origin"]\n\turl = https://me:word@example.com/a\n'
                                             '[url "https://evil.example/"]\n\tinsteadOf = https://example.com/\n[http]\n\textraHeader = X: word\n' % app)
        (home / "other").write_text(planted % "other")
        meta = (await self.do("later", about=["app/.git/config"]))["meta"]
        text = "\n".join(meta["addresses"])
        self.assertIn("url.https://evil.example/.insteadof = https://example.com/", text)
        self.assertIn("remote.origin.url = https://...@example.com/a", text)
        self.assertNotIn("word", text)
        settings = code_guard.git_settings(self.code.watch.configs, env)
        names = {v for k, v in settings.items() if k.startswith("GIT_CONFIG_KEY_")}
        self.assertTrue({"diff.%s.textconv" % n for n in ("d0", "d1", "d2", "far", "included", "other")} <= names, names)
        self.assertFalse([n for n in names if n.startswith("include")])
        # A repository that includes a file still works, and what is set while the command runs does not count.
        (app / ".git" / "config").unlink()
        (app / ".git").rmdir()
        subprocess.run(["git", "init", "-q", "."], cwd=app, check=True, env=env)
        (app / "plain").write_text("[user]\n\tname = included\n")
        subprocess.run(["git", "config", "include.path", "../plain"], cwd=app, check=True, env=env)
        mark = self.base / "planted"
        out = await self.do("exec", network=True, command="git config user.name; git status --short >/dev/null && echo fine; git config core.sshCommand 'touch %s;'; "
                            "git config core.gitProxy 'touch %s;'; git ls-remote ssh://127.0.0.1:1/x; git ls-remote git://127.0.0.1:1/x; true" % (mark, mark))
        self.assertIn("included\nfine", out["text"])
        self.assertFalse(mark.exists(), out["text"])

    async def test_saving_from_the_editor(self):
        path = self.home / "app" / "a.txt"
        path.write_bytes(b"one\r\n")
        path.chmod(0o640)
        version = hashlib.sha256(b"one\r\n").hexdigest()
        out = await self.do("save", path="a.txt", content="two\r\n", version=version)
        self.assertEqual((out["ok"], path.read_bytes(), path.stat().st_mode & 0o777), (True, b"two\r\n", 0o640))
        self.assertEqual(out["meta"]["version"], hashlib.sha256(b"two\r\n").hexdigest())
        for wrong in (version, None, "", 5):
            out = await self.do("save", path="a.txt", content="three", version=wrong)
            self.assertEqual((out["ok"], out["meta"].get("conflict")), (False, True))
        self.assertTrue((await self.do("save", path="new/b.txt", content="", version=None))["ok"])
        (self.home / "app" / "out").symlink_to(self.base)
        for bad in ("../../x", "out/x", "/etc/x", ".", ""):
            self.assertFalse((await self.do("save", path=bad, content="x", version=None))["ok"], bad)
        os.mkfifo(self.home / "app" / "pipe")
        self.assertFalse((await self.do("save", path="pipe", content="x", version=None))["ok"])
        self.assertEqual(path.read_bytes(), b"two\r\n")

    async def test_searches_leave_out_passwords(self):
        for name in (".ssh/id", ".netrc", ".config/gh/hosts.yml", ".aws/credentials", ".cybertron/x", "notes.txt"):
            (self.home / name).parent.mkdir(parents=True, exist_ok=True)
            (self.home / name).write_text("needle")
        for op, args in (("grep", {"pattern": "needle"}), ("glob", {"pattern": "*"})):
            out = await self.code.run("c", op, {"folder": ".", **args})
            self.assertIn("notes.txt", out["text"])
            for name in ("id", "netrc", "hosts", "credentials"):
                self.assertNotIn(name, out["text"], op)
            out = await self.code.run("c", op, {"folder": ".", "path": ".ssh", "private": True, **args})
            self.assertIn("id", out["text"])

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

    @unittest.skipUnless(LINUX, "the filter needs a Linux kernel")
    async def test_really_kept_to_its_folder(self):
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "id").write_text("PRIVATE")
        (self.home / ".bashrc").write_text("a\n")
        (self.home / "notes").write_text("NOTES")
        (self.home / "app" / "link").symlink_to(self.home / ".bashrc")
        out = await self.do("exec", command="cat ~/notes; cat ~/.ssh/id; echo x >> ~/.bashrc; echo x > link; echo x > ~/.zlogin; mkdir ~/bin; rm ~/notes; "
                            "mv ~/.bashrc x; ln ~/.ssh/id y; : > ~/notes; mkdir -p a/b; echo 1 > a/f; mv a/f a/b/f; echo 2 > $TMPDIR/t; cat a/b/f $TMPDIR/t; echo 3 > $XDG_CACHE_HOME/c; "
                            "echo 4 >/dev/null; echo END")
        for text in ("NOTES", "1\n2\n", "END"):
            self.assertIn(text, out["text"])
        self.assertNotIn("PRIVATE", out["text"])
        self.assertEqual(((self.home / ".bashrc").read_text(), (self.home / "notes").read_text()), ("a\n", "NOTES"))
        for name in (".zlogin", "bin", "app/x", "app/y"):
            self.assertFalse((self.home / name).exists(), name)
        out = await self.do("exec", command="cat ~/.ssh/id; echo x > ~/.ssh/new", private=True)
        self.assertIn("PRIVATE", out["text"])
        self.assertFalse((self.home / ".ssh" / "new").exists())
        await self.do("exec", command="echo x > ~/.zlogin; cat ~/.ssh/id > stolen", wide=True)
        self.assertEqual(((self.home / ".zlogin").read_text(), (self.home / "app" / "stolen").read_text()), ("x\n", ""))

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
