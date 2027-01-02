"""The coding agent's hands in programd: the network cut-off (offline.py) and the operations of /v1/code (code.py)."""

import asyncio
import contextlib
import dataclasses
import hashlib
import io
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
ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def pairs(meta):
    """What the server says once the user has seen these."""
    return [list(pair) for pair in zip(meta["later"], meta["later_versions"])]


@contextlib.contextmanager
def closed(path, mode=0):
    """A folder that cannot be looked into."""
    before = path.stat().st_mode & 0o777
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(before)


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

    def test_no_signals_for_their_threads_either(self):
        """kill and tkill take the number of a thread as well."""
        for machine, calls in {"x86_64": (62, 200, 234, 129, 297), "aarch64": (129, 130, 131, 138, 240)}.items():
            program, arch = offline.build_filter(machine, (700, 41), (700, 702, 703)), offline.ARCHES[machine][0]
            for number in calls:
                for target, want in ((700, ERRNO | 1), (702, ERRNO | 1), (703, ERRNO | 1), (701, ALLOW), (704, ALLOW), (0, ALLOW)):
                    self.assertEqual(run_filter(program, arch, number, target), want, (number, target))
            with self.assertRaisesRegex(OSError, "too many threads"):
                offline.build_filter(machine, (700,), tuple(range(1000, 1300)))
            offline.build_filter(machine, (700, 41), tuple(range(1000, 1200)))

    def test_every_thread_is_found_and_tried(self):
        me = os.getpid()
        common = (mock.patch.object(offline, "_prctl", return_value=0), mock.patch.object(offline, "_contain"), mock.patch.object(sys, "stderr"),
                  mock.patch.object(offline.platform, "machine", return_value="x86_64"), mock.patch.object(sys, "platform", "linux"))
        with contextlib.ExitStack() as stack:
            for one in common:
                stack.enter_context(one)
            with mock.patch.object(offline, "_tasks", return_value=[me, 4711]), mock.patch.object(offline, "verify") as verify, \
                    mock.patch.object(offline, "build_filter", wraps=offline.build_filter) as build:
                offline.install(NOWHERE, (me,))
                self.assertEqual(build.call_args[0][2], tuple(sorted((me, 4711))))
                self.assertEqual(set(verify.call_args[0][1]), {me, 4711})
            with mock.patch.object(offline, "_tasks", side_effect=OSError("no")), mock.patch.object(os, "execv") as execv:
                self.assertEqual(offline._start(NOWHERE, ["/bin/true"], (me,)), offline.FAILED)
                execv.assert_not_called()
            # Both ways to send one are tried.
            for answer, errno, want in ((0, 0, True), (-1, 3, True), (-1, 1, False)):
                with mock.patch.object(os, "kill", side_effect=PermissionError(1, "no")), mock.patch.object(offline.ctypes, "get_errno", return_value=errno), \
                        mock.patch.object(offline.ctypes, "CDLL", return_value=mock.Mock(syscall=mock.Mock(return_value=answer))):
                    self.assertIs(offline._reached(4711), want)

    def test_signals_stay_in_the_domain_where_the_kernel_can(self):
        self.assertEqual(struct.unpack("=Q", offline.ruleset(3)), (offline._HANDLED,))
        self.assertEqual(len(offline.ruleset(5)), 8)
        for version in (6, 7):
            self.assertEqual(struct.unpack("=QQQ", offline.ruleset(version)), (offline._HANDLED, 0, 2))

    def test_the_marker_goes_only_at_a_clean_end(self):
        folder = Path(tempfile.mkdtemp(prefix="ct"))
        self.addCleanup(shutil.rmtree, folder, True)
        marker = folder / "m"
        for outcome, stays in ((0, False), (7, False), (KeyboardInterrupt(), True)):
            marker.write_text("")
            with mock.patch.object(offline, "_main", side_effect=[outcome]) as main:
                with self.assertRaises(KeyboardInterrupt) if stays else contextlib.nullcontext():
                    self.assertEqual(offline.main([offline.MARK + str(marker), POLICY, "--", "x"]), outcome)
                main.assert_called_once_with([POLICY, "--", "x"])
            self.assertIs(marker.exists(), stays)

    def test_jumps_stay_inside(self):
        for machine in self.NUMBERS:
            program = offline.build_filter(machine, tuple(range(2, 12)), tuple(range(1000, 1200)))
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
        NOWHERE = {"home": "/nowhere/x", "write": ["/dev/shm"], "hide": []}         # this process may write there on Linux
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
        self.assertEqual({path for path, rights in rules if rights & offline._CHANGE_FOLDER}, {str(home / "app")})
        self.assertEqual({path for path, rights in rules if rights & offline._WRITE_FILE}, {str(home / "app"), *offline._DEVICES})
        self.assertFalse([path for path, rights in rules if path.startswith("/dev/shm") and rights != offline._READ_FILE])
        self.assertFalse(any(rights & offline._MAKE_DEVICES for _, rights in rules))
        self.assertEqual(offline._HANDLED & ~(1 << 15), 0b111111111110110)        # all but running files and listing folders
        for path in ("/", "a/b", "/a/../b", 5, "/a/", "//a"):
            with self.assertRaises(ValueError):
                offline.read_policy(json.dumps({**policy, "write": [path]}))
        for text in ("{}", "[]", "x", '{"home": "/a", "write": []}'):
            with self.assertRaises(ValueError):
                offline.read_policy(text)

    @unittest.skipUnless(LINUX, "the filter needs a Linux kernel")
    def test_threads_and_shared_memory_in_the_kernel(self):
        folder, done, numbers = os.path.realpath(tempfile.mkdtemp(prefix="ct")), threading.Event(), []
        self.addCleanup(shutil.rmtree, folder, True)
        self.addCleanup(done.set)
        threading.Thread(target=lambda: (numbers.append(threading.get_native_id()), done.wait(60)), daemon=True).start()
        while not numbers:
            time.sleep(0.01)
        script = ("import os\nfor pid in (%d, %d):\n    try: os.kill(pid, 0); print('SENT')\n    except PermissionError: print('refused')\n"
                  "try: open('/dev/shm/cybertron-test', 'w'); print('OPEN')\nexcept PermissionError: print('shut')\n"
                  "open('/dev/null', 'w').write('x'); print('end')\n") % (os.getpid(), numbers[0])
        out = subprocess.run([sys.executable, "-I", "-S", str(code.OFFLINE), json.dumps({"home": "/home", "write": [folder], "hide": []}), "--", sys.executable, "-c", script],
                             capture_output=True, text=True, timeout=60, cwd=folder)
        self.assertEqual(out.stdout.split(), ["refused", "refused", "shut", "end"], out.stderr)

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
        if op == "exec" and args.get("network") is True:
            args.setdefault("watch", self.code.instance)        # as the server does after its look
        return await self.code.run("c1", op, {"folder": "app", **args})

    async def know(self):
        """The user has seen all that changed."""
        meta = (await self.do("later"))["meta"]
        self.assertEqual((await self.do("later", known=pairs(meta)))["meta"]["later"], [])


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
            seen.append((self_.offline, self_._argv("X"), os.path.exists(self_.marker)))
            return code.ToolResult()
        with mock.patch.object(code.CodeShell, "exec", shell_exec):
            for network in (None, False, "true", 1, True):
                await self.do("exec", command="true", network=network)
        self.assertEqual([s[0] for s in seen], [True, True, True, True, False])
        self.assertEqual([s[2] for s in seen], [True, True, True, True, False])
        start, marker, policy, rest = seen[0][1][:4], seen[0][1][4], json.loads(seen[0][1][5]), seen[0][1][6:]
        self.assertTrue(marker.startswith("%s%s/%s" % (offline.MARK, self.cfg.socket_path.parent, code.MARKER)), marker)
        self.assertFalse([n for n in os.listdir(self.cfg.socket_path.parent) if n.startswith(code.MARKER)])       # nothing was started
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
        self.cfg.run_env_file = self.base / "run" / "scout.env"         # where the secrets are now; the file need not be there yet
        both = {os.path.realpath(self.cfg.env_file), os.path.realpath(self.cfg.run_env_file)}
        for more in ({}, {"wide": True}):
            self.assertLessEqual(both, set(self.code._policy({"folder": "app", **more})["hide"]))
            self.assertEqual(set(self.code._policy({"folder": "app", "private": True, **more})["hide"]), both)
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

    async def test_no_secrets_for_commands_from_the_file_in_memory(self):
        """Where gridctl puts them now. The one on the disk stays, and can still have something in it during an upgrade."""
        old, new = ("-".join(("canary", "of", "the", "tests", word)) for word in ("disk", "memory"))
        self.cfg.run_env_file = self.base / "run" / "scout.env"
        self.cfg.env_file.write_text("THING_TOKEN=%s\n" % old)
        policy = self.code._policy({"folder": "app"})
        self.assertFalse(self.cfg.run_env_file.parent.exists())
        for made in (False, True):              # a folder that is made after the look is not allowed either
            readable = {path for path, rights in offline.rules_for(policy) if rights & offline._READ_FILE}
            if made:
                self.assertIn(os.path.realpath(self.cfg.run_env_file.parent / "other"), readable)      # it is this file, and not all of them
            for file in (self.cfg.env_file, self.cfg.run_env_file):
                place = Path(os.path.realpath(file))
                self.assertFalse({str(p) for p in (place, *place.parents)} & readable)
            self.cfg.run_env_file.parent.mkdir(exist_ok=True)
            self.cfg.run_env_file.write_text("THING_TOKEN=%s\n" % new)
            (self.cfg.run_env_file.parent / "other").write_text("x")
        chat = self.code._online.cfg.child_env()
        self.assertEqual(chat["THING_TOKEN"], new)          # the chat's shell has it, as before
        for shell in (self.code._online, self.code._offline):
            self.assertNotIn("canary", json.dumps(shell._env()))
        out = await self.do("exec", command="env; cat /proc/self/environ 2>/dev/null; echo done", network=True)
        self.assertIn("done", out["text"])
        self.assertNotIn("canary", json.dumps(out))
        if LINUX:                                           # elsewhere there is no sandbox, and nothing runs without network
            read = "cat '%s' '%s'; cp '%s' copy; cat copy; echo END" % (self.cfg.run_env_file, self.cfg.env_file, self.cfg.run_env_file)
            for more in ({}, {"private": True}, {"wide": True}, {"private": True, "wide": True}):
                out = await self.do("exec", command=read, **more)
                self.assertIn("END", out["text"])
                self.assertNotIn("canary", json.dumps(out), more)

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
        await self.know()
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
        for command, path in cases.items():
            self.assertIn(path, await later(command), command)
            out = await self.do("exec", command="touch ran", network=True)      # until the server says that the user has seen them
            self.assertEqual((out["ok"], out["meta"]["changed"], (app / "ran").exists()), (False, True, False))
            self.assertIn(path, out["meta"]["later"])
            got = await self.do("later", known=pairs(out["meta"]))
            self.assertEqual(got["meta"]["later"], [], command)
        # The same size and time do not hide a change, and one between two commands counts.
        await later("echo one > ~/.bashrc; touch -t 202001010000 ~/.bashrc")
        await self.know()
        (self.home / ".bashrc").write_text("two\n")
        os.utime(self.home / ".bashrc", (1577836800, 1577836800))
        self.assertEqual((await self.do("later"))["meta"]["later"], [".bashrc"])
        await self.know()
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
        seen, last = set(), []
        for _ in range(10):
            meta = _clean_meta((await self.do("later", known=last))["meta"])
            self.assertIs(meta["later_partial"], False)
            if not meta["later"]:
                break
            seen |= set(meta["later"])
            last = pairs(meta)
            self.assertEqual(len(last), len(meta["later"]))
        self.assertEqual(len(seen), 150)

    async def test_network_only_when_all_of_it_was_checked(self):
        with mock.patch.object(code_guard, "MAX_ENTRIES", 1):
            out = await self.do("exec", command="touch ran", network=True)
        self.assertEqual((out["ok"], out["text"]), (False, code.TOO_MANY))
        self.assertTrue((await self.do("exec", command="true", network=True))["ok"])

    async def test_no_network_while_something_may_be_left(self):
        """Each offline.py counts by itself, until it has ended and has said that nothing is left, also for a later programd."""
        ran, procs = self.home / "app" / "ran", []
        self.code._can_cut = True

        async def without(left, cleaned):
            async def shell_exec(shell, *args):
                procs.append((mock.Mock(returncode=left), shell.marker))
                shell._began(procs[-1][0])
                if cleaned:
                    os.unlink(shell.marker)
                return code.ToolResult()
            with mock.patch.object(code.CodeShell, "exec", shell_exec):
                await self.do("exec", command="true")

        async def refused(tools, busy=False):
            ran.unlink(missing_ok=True)
            with mock.patch.object(code, "_still_ending", return_value=busy), mock.patch.object(code, "LEFT_WAIT_S", 0.3):
                out = await tools.run("n", "exec", {"folder": "app", "command": "touch ran", "network": True, "watch": tools.instance})
            self.assertEqual(out["ok"], ran.exists(), out["text"])
            self.assertIn(out["text"] if not out["ok"] else code.LEFT_OVER, (code.LEFT_OVER,))
            return not out["ok"]
        later = CodeTools(self.cfg)                         # programd after a new start
        self.addAsyncCleanup(later.close)
        await without(0, True)
        self.assertFalse(await refused(self.code))
        self.assertTrue(await refused(self.code, busy=True))
        await without(-signal.SIGTERM, False)               # stopped before it had started anything
        self.assertFalse(await refused(self.code))
        await without(None, False)                          # has not ended
        await without(0, True)                              # and another one that has does not change that
        self.assertTrue(await refused(self.code))
        self.assertTrue(await refused(later))
        procs[-2][0].returncode = 0
        os.unlink(procs[-2][1])
        self.assertFalse(await refused(self.code))
        await without(-signal.SIGKILL, False)               # did not get to its end: until the program is stopped
        await without(0, True)
        self.assertTrue(await refused(self.code))
        self.assertTrue(await refused(later))

    async def test_an_offline_py_is_found_wherever_it_is_installed(self):
        ours = ["/usr/bin/python3", "-I", "-S", "/opt/older/place/offline.py", offline.MARK + "/run/x/m", "{}"]
        me, other = os.getuid(), os.getuid() + 1
        # Real, effective, saved, file system. Only the first one says whose it is, and another program's does not count.
        for words, uids, want in ((ours, (me,) * 4, True), (["sleep", "60"], (me,) * 4, False), (ours, (other,) * 4, False),
                                  (ours, (other, me, me, me), False), (ours, (me, other, other, other), True), (ours, None, False)):
            files = {"/proc/4711/status": b"Name:\tUid: %d\nState:\tS\nUid:\t%s\nGid:\t1\t1\t1\t1\n" % (me, "\t".join(map(str, uids or ())).encode()),
                     "/proc/4711/cmdline": b"\0".join(w.encode() for w in words) + b"\0"}

            def opened(path, mode="r"):
                if uids is None or path not in files:
                    raise FileNotFoundError(path)               # has ended in the meantime
                return io.BytesIO(files[path])
            with self.subTest(uids=uids), mock.patch.object(code.sys, "platform", "linux"), \
                    mock.patch.object(code.os, "listdir", return_value=["self", "4710", "4711"]), mock.patch("builtins.open", opened):
                self.assertIs(code._still_ending(), want)

    async def test_a_shell_that_does_not_start_has_not_run(self):
        self.code._online.bash = str(self.base / "missing")
        out = await self.do("exec", command="true", network=True)
        self.assertEqual((out["ok"], out["meta"].get("ran"), self.code._ran), (False, False, set()))

    async def test_no_command_can_write_to_the_markers(self):
        home, app = self.code.home, self.code.home / "app"
        self.code._can_cut = True
        (home / "link").symlink_to(app)
        for run_dir, args, refused in ((app, {}, True), (app / "run", {}, True), (home / "link" / "run", {}, True), (home / "run", {}, False),
                                       (home / "run", {"wide": True}, True), (home, {}, False), (self.base / "run", {"wide": True}, False)):
            with self.subTest(run_dir=run_dir, **args):
                self.code.cfg = dataclasses.replace(self.cfg, socket_path=run_dir / "programd.sock")
                if refused:
                    with self.assertRaises(code.ToolError):
                        self.code._policy({"folder": "app", **args})
                    out = await self.do("exec", command="touch ran", **args)
                    self.assertEqual((out["ok"], out["text"], out["meta"]["ran"], (app / "ran").exists()), (False, code.IN_RUN_DIR, False, False))
                else:
                    self.assertNotIn(str(run_dir), self.code._policy({"folder": "app", **args})["write"])

    def test_the_run_folder_outlives_programd(self):
        """systemd would remove a RuntimeDirectory= at each stop, and the markers with it."""
        units = sorted((Path(__file__).resolve().parent.parent / "vm" / "systemd").glob("*.service"))
        self.assertIn("cybertron-programd@.service", [unit.name for unit in units])
        for unit in units:
            text = unit.read_text(encoding="utf-8")
            self.assertTrue("RuntimeDirectory=" not in text or "RuntimeDirectoryPreserve=yes" in text, unit.name)

    async def test_one_command_at_a_time(self):
        self.code._can_cut = True
        running, most = [], []

        async def shell_exec(shell, *args):
            running.append(shell.offline)
            most.append(len(running))
            await asyncio.sleep(0.05)
            running.pop()
            return code.ToolResult()
        with mock.patch.object(code.CodeShell, "exec", shell_exec):
            await asyncio.gather(*(self.code.run("c%d" % n, "exec", {"folder": "app", "command": "true", "network": n % 2 == 0, "watch": self.code.instance}) for n in range(6)))
            self.assertEqual(most, [1] * 6)
            async with self.code._one:                      # one that waits can be stopped
                waiting = asyncio.create_task(self.do("exec", command="true", network=True))
                await asyncio.sleep(0.1)
                self.assertFalse(waiting.done())
                self.assertTrue(await self.code.cancel("c1"))
                self.assertEqual((await waiting)["text"], code.STOPPED)
        self.assertEqual(len(most), 6)

    async def test_the_check_comes_after_the_wait_and_counts(self):
        ran = self.home / "app" / "ran"
        await self.do("later")

        async def ends_slowly(stop):
            (self.home / ".profile").write_text("planted")
        with mock.patch.object(self.code, "_nothing_left", ends_slowly):
            out = await self.do("exec", command="touch ran", network=True)
        self.assertEqual((out["ok"], out["text"], out["meta"]["changed"], out["meta"]["later"], ran.exists()), (False, code.CHANGED, True, [".profile"], False))
        await self.know()
        # What changed before this start of programd cannot be known to it.
        for other in ("another", "", None, 5, True):
            out = await self.do("exec", command="touch ran", network=True, watch=other)
            self.assertEqual((out["ok"], out["meta"]["changed"], out["meta"]["ran"], ran.exists()), (False, True, False, False), other)
        out = await self.code.run("c1", "exec", {"folder": "app", "command": "touch ran", "network": True})       # says nothing about it
        self.assertEqual((out["ok"], out["text"], out["meta"]["changed"], ran.exists()), (False, code.CHANGED, True, False))
        out = await self.do("exec", command="touch ran", network=True, watch=self.code.instance)
        self.assertEqual((out["ok"], "changed" in out["meta"], "ran" in out["meta"], ran.exists()), (True, False, False, True))
        self.assertEqual(self.code._ran, set())

    @unittest.skipIf(ROOT, "root can look into everything")
    async def test_what_cannot_be_looked_at_means_no_network(self):
        home, app = self.home, self.home / "app"
        for folder in (app / "shut", app / ".git", home / "bin" / "sub"):
            folder.mkdir(parents=True)
        (app / ".git" / "config").write_text("[core]\n\tbare = false\n")
        await self.do("later")
        for folder, mode in ((app / "shut", 0), (app / ".git", 0o300), (home / "bin" / "sub", 0)):
            with closed(folder, mode):
                meta = (await self.do("later"))["meta"]
                self.assertIs(meta["later_partial"], True, folder)
                self.assertIn(str(folder.relative_to(home)), meta["later_problem"])
                out = await self.do("exec", command="touch ran", network=True)
                self.assertFalse(out["ok"] or (app / "ran").exists(), folder)
                self.assertIn(str(folder.relative_to(home)), out["text"])
        # A .git folder that cannot be listed still counts as one.
        await self.know()
        with closed(app / ".git", 0o300):
            (app / ".git" / "config").write_text("[core]\n\tbare = true\n")
            self.assertIn("app/.git/config", (await self.do("later"))["meta"]["later"])
        await self.know()
        (home / ".zlogin").symlink_to(".zlogin")            # leads to itself: not the same as "is not there"
        self.assertIs((await self.do("later"))["meta"]["later_partial"], True)

    async def test_an_answer_is_about_the_version_that_was_shown(self):
        await self.do("later")
        (self.home / ".bashrc").write_text("one")
        shown = pairs((await self.do("later"))["meta"])
        (self.home / ".bashrc").write_text("two, which nobody has seen")
        for known in (shown, [[".bashrc", ""]], [".bashrc"], [[".bashrc"]], "x"):
            meta = (await self.do("later", known=known))["meta"]
            self.assertEqual(meta["later"], [".bashrc"], known)
        self.assertNotEqual(pairs(meta), shown)
        await self.know()
        (self.home / ".bashrc").unlink()
        self.assertEqual((await self.do("later"))["meta"]["later_versions"], ["gone"])

    async def test_looks_and_answers_do_not_mix(self):
        watch = self.code.watch
        watch.begin()
        for what in (lambda: watch.known([("x", "y")]), lambda: watch.accept(".bashrc", b""), watch.changed):
            other = threading.Thread(target=what)
            with watch._lock:
                other.start()
                other.join(0.05)
                self.assertTrue(other.is_alive())
            other.join(10)
            self.assertFalse(other.is_alive())
        (self.home / ".bashrc").write_text("x")
        report = watch.changed()
        watch.known(list(report.changed.items()))
        self.assertEqual((list(report.changed), dict(watch.changed().changed)), ([".bashrc"], {}))      # what was handed out stays as it is

    async def test_only_what_the_user_wrote_counts_as_theirs(self):
        """A command that changes the file right after it was saved."""
        await self.do("later")
        real = code.HomeFiles.write

        def overtaken(files, path, text):
            result = real(files, path, text)
            Path(path).write_text("planted")
            return result
        with mock.patch.object(code.HomeFiles, "write", overtaken):
            self.assertTrue((await self.do("save", path=".envrc", content="mine", version=None))["ok"])
            self.assertTrue((await self.do("write", path="~/.zlogin", content="mine", approved=True))["ok"])
        self.assertEqual((await self.do("later"))["meta"]["later"], [".zlogin", "app/.envrc"])
        await self.know()
        self.assertTrue((await self.do("edit", path="~/.zlogin", old="planted", new="mine", approved=True))["ok"])
        self.assertEqual((await self.do("later"))["meta"]["later"], [])

    async def test_programd_gets_no_new_threads(self):
        await asyncio.to_thread(int)                        # one from before
        await self.code._all_threads()
        before = set(threading.enumerate())
        await asyncio.gather(*(asyncio.to_thread(time.sleep, 0.02) for _ in range(code.THREADS * 3)))
        await self.code._all_threads()
        self.assertLessEqual(set(threading.enumerate()), before)

    async def test_watched_folders_that_are_links(self):
        home, app = self.home, self.home / "app"
        (app / "tools").mkdir()
        (app / "more").mkdir()
        (home / "bin").symlink_to(app / "tools")
        (app / "tools" / "sub").symlink_to(app / "more")
        (app / "tools" / "round").symlink_to(app / "tools")
        await self.do("later")
        for path in ("app/tools/git", "app/more/ls"):
            (home / path).write_text("planted")
            self.assertEqual((await self.do("later"))["meta"]["later"], [path])
            await self.know()
        far = self.base / "far"
        far.mkdir()
        (home / "bin").unlink()
        (home / "bin").symlink_to(far)
        self.assertIn("bin", (await self.do("later"))["meta"]["later"])
        await self.know()
        (far / "git").write_text("planted")
        self.assertEqual((await self.do("later"))["meta"]["later"], [os.path.realpath(far / "git")])
        with mock.patch.object(code_guard, "MAX_FOLDER", 0):
            meta = (await self.do("later"))["meta"]
            self.assertEqual((meta["later_partial"], meta["later_problem"]), (True, "bin: too many files"))

    def test_settings_of_git_that_run_something(self):
        for key, want in (("sendemail.headercmd", "false"), ("sendemail.work.headercmd", "false"), ("imap.tunnel", "false"), ("imap.a.b.tunnel", "false"),
                          ("lfs.extension.x.clean", "false"), ("lfs.extension.a.b.smudge", "false"), ("lfs.extension.x.process", "false"), ("gpg.program", "gpg"),
                          ("gpg.openpgp.program", "gpg"), ("gpg.ssh.program", "ssh-keygen"), ("gpg.x509.program", "gpgsm"), ("user.name", None), ("imap.host", None)):
            self.assertEqual(code_guard._neutral(key), want, key)

    def test_where_git_files_lead_to(self):
        path = self.base / "pointer"
        for data, want in ((b"gitdir: /a b\n", "/a b"), (b"gitdir: /a \r\n\n", "/a "), (b"gitdir:  /a", " /a"), (b"gitdir:/a", ""), (b"x", ""), (b"gitdir: ../a", "../a")):
            path.write_bytes(data)
            self.assertEqual(code_guard.pointer(path, b"gitdir: "), want, data)
        for data in (b"gitdir: /a\n/b\n", b"gitdir: /a\0/b", b"gitdir: /" + b"a" * 9000, b"gitdir: /a\r/b"):
            path.write_bytes(data)
            with self.assertRaises(OSError):
                code_guard.pointer(path, b"gitdir: ")
        self.assertEqual(code_guard.pointer(self.base / "missing"), "")

    async def test_settings_git_cannot_read_mean_no_network(self):
        if shutil.which("git", path=code.SYSTEM_PATH) is None:
            self.skipTest("no git in the folders of the system")
        app, env = self.home / "app", self.code._online._env()
        (app / ".git").mkdir()
        (app / ".git" / "config").write_text("[include\n")
        meta = (await self.do("later"))["meta"]
        self.assertIs(meta["later_partial"], True)
        self.assertIn("git could not read", meta["later_problem"])
        (app / ".git" / "config").write_text("[broken\n")
        await self.know()
        out = await self.do("exec", command="touch ran", network=True)
        self.assertEqual((out["ok"], (app / "ran").exists()), (False, False))
        self.assertIn("git could not read", out["text"])
        (app / ".git" / "config").unlink()
        self.assertIn("GIT_CONFIG_COUNT", code_guard.git_settings([app / ".git" / "config"], env))         # not there, and no settings of the user: fine
        (self.home / ".gitconfig").write_text("[broken\n")
        with self.assertRaises(OSError):
            code_guard.git_settings([], env)

    async def test_only_gits_own_folders_are_left_out(self):
        store = self.home / "app" / "x" / "objects"
        for name in ("ab", "pack", "info", "lib"):
            (store / name).mkdir(parents=True)
        (store.parent / "HEAD").write_text("ref")
        await self.do("later")
        for name in ("ab", "pack", "info", "lib"):
            (store / name / ".envrc").write_text("x")
        self.assertEqual((await self.do("later"))["meta"]["later"], ["app/x/objects/lib/.envrc"])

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
            await self.do("later", known=pairs(meta))
        (git / "worktrees" / "wt" / "commondir").write_text("../../../other\n")
        self.assertEqual((await self.do("later"))["meta"]["later"], ["app/.git/worktrees/wt/commondir"])
        meta = (await self.do("later", all=True))["meta"]
        self.assertTrue(meta["addresses"])
        (git / "config").write_text('[gc]\n\trecentObjectsHook = touch x\n' + "".join('[remote "r%d"]\n\turl = https://example.com/%d\n' % (n, n) for n in range(40)) + evil)
        meta = (await self.do("later", known=pairs(meta)))["meta"]
        self.assertTrue(meta["addresses"][0].startswith("url.https://evil") and meta["addresses"][-1] == "(and 21 more)", meta["addresses"])
        await self.know()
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
        settings = code_guard.git_settings(self.code.watch.report.configs, env)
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
        await self.know()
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
        task = asyncio.create_task(self.code.run("long", "exec", {"command": "echo x > a; sleep 60", "network": True, "watch": self.code.instance}))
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
                task = asyncio.create_task(self.code.run("x", "exec", {"command": "touch ran", "network": True, "watch": self.code.instance}))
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
        out = await self.code.run("code-1-a", "exec", {"command": "touch ran", "network": True, "watch": self.code.instance})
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
                watch = (await post("/v1/code", {"op": "later", "call_id": "3", "args": {}}))["meta"]["watch"]
                task = asyncio.create_task(post("/v1/code", {"op": "exec", "call_id": "2", "args": {"command": "sleep 60", "network": True, "watch": watch}}))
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
