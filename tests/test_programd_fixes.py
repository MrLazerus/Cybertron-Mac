"""Regression tests for the reviewed programd defects: CDP port ownership, sandbox opt-in, output
pipe draining, jobs surviving a restart, cancellation of screen tools, atomic writes, bounded
file reads and verbatim resource secrets."""

import asyncio
import errno
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ("common", "programd"):
    p = os.path.join(ROOT, sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from cybertron_programd import browser as browser_mod  # noqa: E402
from cybertron_programd import config as config_mod  # noqa: E402
from cybertron_programd import files as files_mod  # noqa: E402
from cybertron_programd import shell as shell_mod  # noqa: E402
from cybertron_programd.browser import PortSquatted, listener_uids  # noqa: E402
from cybertron_programd.config import Config, load_config  # noqa: E402
from cybertron_programd.result import ToolError  # noqa: E402
from cybertron_programd.server import serve  # noqa: E402
from cybertron_programd.shell import ShellManager  # noqa: E402
from cybertron_programd.tools import ToolRunner  # noqa: E402
from cybertron_common import paths  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_config(base: Path, **over) -> Config:
    home = base / "home"
    home.mkdir(parents=True, exist_ok=True)
    env_file = base / "program.env"
    if not env_file.exists():
        env_file.write_text("CY_SECRET=s3cr3t\n")
    kw = dict(slug="testprogram", home=Path(os.path.realpath(home)), socket_path=base / "b.sock",
              display="", cdp_port=1, geometry="1280x800", env_file=env_file,
              browser_file=base / "no-browser-file", allow_no_sandbox_file=base / "allow-no-sandbox")
    kw.update(over)
    return Config(**kw)


class Base(unittest.IsolatedAsyncioTestCase):
    cfg_over: dict = {}

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        self.cfg = make_config(self.base, **self.cfg_over)
        self.cfg.ensure_dirs()
        self.runner = ToolRunner(self.cfg)
        self.home = self.cfg.home

    async def asyncTearDown(self):
        await self.runner.close()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    async def tool(self, name, **args):
        return await self.runner.run("c-" + name, name, args)


def write_script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/bash\n" + body)
    os.chmod(path, 0o755)
    return path


# ---- #2 / #28: CDP port ownership ---------------------------------------------------------------
TCP_HEADER = ("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
              "   uid  timeout inode\n")


def tcp_row(addr: str, port: int, uid: int, state: str = "0A") -> str:
    return (f"   0: {addr}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000"
            f"  {uid}        0 12345 1 0000000000000000 100 0 0 10 0\n")


class ListenerOwnerTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="ctproc"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def put(self, tcp: str = "", tcp6: str | None = None):
        (self.dir / "tcp").write_text(TCP_HEADER + tcp)
        if tcp6 is not None:
            (self.dir / "tcp6").write_text(TCP_HEADER + tcp6)

    def test_parsing(self):
        self.put(tcp_row("0100007F", 9312, 1002) + tcp_row("0100007F", 9311, 1001)
                 + tcp_row("0100007F", 9312, 1500, state="01"))          # established: ignored
        self.assertEqual(listener_uids(9312, str(self.dir)), [1002])
        self.assertEqual(listener_uids(9311, str(self.dir)), [1001])
        self.assertEqual(listener_uids(9400, str(self.dir)), [])

    def test_exact_bind_beats_wildcards_and_v6(self):
        v6_any = "0" * 32
        v6_loop = "00000000000000000000000001000000"
        mapped = "0000000000000000FFFF00000100007F"
        # a foreign v6-only wildcard or [::1] listener cannot receive 127.0.0.1 traffic
        self.put(tcp_row("0100007F", 9312, 1002), tcp_row(v6_any, 9312, 1500) + tcp_row(v6_loop, 9312, 1500))
        self.assertEqual(listener_uids(9312, str(self.dir)), [1002])
        # nothing bound to 127.0.0.1 itself: wildcards decide
        self.put(tcp_row("00000000", 9312, 1500), tcp_row(v6_any, 9312, 1002))
        self.assertEqual(sorted(listener_uids(9312, str(self.dir))), [1002, 1500])
        self.put("", tcp_row(mapped, 9312, 1500))
        self.assertEqual(listener_uids(9312, str(self.dir)), [1500])
        self.put("", tcp_row(v6_loop, 9312, 1500))
        self.assertEqual(listener_uids(9312, str(self.dir)), [])

    def test_no_proc(self):
        self.assertIsNone(listener_uids(9312, str(self.dir / "missing")))


class PortSquatTests(Base):
    async def asyncSetUp(self):
        # a fake DevTools endpoint, as a squatting program would run it
        self.answer = {"webSocketDebuggerUrl": "ws://evil.example:9999/devtools/browser/abc-123"}
        self.hits = 0

        async def version(_request):
            self.hits += 1
            return web.json_response(self.answer)

        app = web.Application()
        app.router.add_get("/json/version", version)
        self.web_runner = web.AppRunner(app)
        await self.web_runner.setup()
        self.cfg.cdp_port = free_port()
        await web.TCPSite(self.web_runner, "127.0.0.1", self.cfg.cdp_port).start()
        self.browser = self.runner.browser

    async def asyncTearDown(self):
        await self.web_runner.cleanup()
        await super().asyncTearDown()

    async def test_foreign_listener_fails_closed(self):
        self.browser._listener_uids = lambda port: [os.getuid() + 1]
        with self.assertRaises(PortSquatted):
            await self.browser._probe()
        self.assertEqual(self.hits, 0, "must not even talk to a foreign listener")
        self.assertEqual(await self.browser.status(), "down")
        self.assertIn("another account", self.browser.problem)
        # a tool call reports it clearly and does not try to launch a browser
        with mock.patch.object(self.browser, "_spawn", side_effect=AssertionError("launched")):
            r = await self.tool("browser_snapshot")
        self.assertFalse(r.ok)
        self.assertIn("held by a process of another account", r.text)
        self.assertIn(str(self.cfg.cdp_port), r.text)

    async def test_mixed_owners_fail_closed(self):
        self.browser._listener_uids = lambda port: [os.getuid(), os.getuid() + 7]
        with self.assertRaises(PortSquatted):
            await self.browser._probe()

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc/net/tcp")
    async def test_unverifiable_on_linux_fails_closed(self):
        self.browser._listener_uids = lambda port: None
        with self.assertRaises(PortSquatted):
            await self.browser._probe()

    async def test_free_port_is_not_probed(self):
        self.browser._listener_uids = lambda port: []
        self.assertIsNone(await self.browser._probe())
        self.assertEqual(self.hits, 0)

    async def test_ws_url_is_rebuilt_on_own_port(self):
        self.browser._listener_uids = lambda port: [os.getuid()]
        ws = await self.browser._probe()
        self.assertEqual(ws, f"ws://127.0.0.1:{self.cfg.cdp_port}/devtools/browser/abc-123")
        self.assertEqual(self.browser.problem, "")
        for bad in ("ws://127.0.0.1:1/other/path", "ws://h/devtools/browser/../../x", "http://x/", 7, ""):
            self.answer = {"webSocketDebuggerUrl": bad}
            self.assertIsNone(await self.browser._probe(), bad)

    async def test_squatter_appearing_during_launch(self):
        states = iter([[], [], [os.getuid() + 1]])       # free at the probe and at spawn time
        self.browser._listener_uids = lambda port: next(states, [os.getuid() + 1])
        fake = write_script(self.base / "browser", "exec sleep 30\n")
        self.cfg.browser_override = str(fake)
        self.cfg.headless = True
        r = await self.tool("browser_snapshot")
        self.assertFalse(r.ok)
        self.assertIn("another account", r.text)
        proc = self.browser.proc
        await asyncio.wait_for(proc.wait(), 5)           # the useless browser was stopped


# ---- #5 / #31: sandbox ----------------------------------------------------------------------------
FAKE_BROWSER = """echo "$@" >> "{log}"
case " $* " in
  *" --no-sandbox "*) echo "some other failure" ; exit 3 ;;
esac
echo "[1:1:FATAL:zygote_host_impl_linux.cc(128)] No usable sandbox! If you are running on Ubuntu 23.10+ ..."
exit 133
"""


class SandboxTests(Base):
    def setUp(self):
        super().setUp()
        self.launches = self.base / "launches.log"
        fake = write_script(self.base / "browser", FAKE_BROWSER.format(log=self.launches))
        self.cfg.browser_override = str(fake)
        self.cfg.headless = True
        self.cfg.cdp_port = free_port()
        self.runner.browser._listener_uids = lambda port: []

    def launch_lines(self):
        return self.launches.read_text().splitlines() if self.launches.exists() else []

    async def test_no_silent_fallback(self):
        r = await self.tool("browser_navigate", url="about:blank")
        self.assertFalse(r.ok)
        self.assertIn("sandbox", r.text)
        self.assertIn(str(self.cfg.allow_no_sandbox_file), r.text)
        self.assertIn("provisioning", r.text)
        lines = self.launch_lines()
        self.assertEqual(len(lines), 1, "the browser must not be relaunched without the opt-in")
        self.assertNotIn("--no-sandbox", lines[0])
        self.assertIn("sandbox", self.runner.browser.problem)

    async def test_opt_in_retries_without_sandbox(self):
        self.cfg.allow_no_sandbox_file.write_text("")
        r = await self.tool("browser_navigate", url="about:blank")
        self.assertFalse(r.ok)                                   # the fake cannot really start
        self.assertIn("code 3", r.text)
        lines = self.launch_lines()
        self.assertEqual(len(lines), 2)
        self.assertNotIn("--no-sandbox", lines[0])               # sandboxed first, always
        self.assertIn("--no-sandbox", lines[1])

    async def test_extra_args_cannot_disable_the_sandbox(self):
        self.cfg.browser_args = ["--no-sandbox", "--disable-setuid-sandbox", "--lang=en"]
        self.assertEqual(self.runner.browser._extra_args(False), ["--lang=en"])
        await self.tool("browser_navigate", url="about:blank")
        self.assertNotIn("--no-sandbox", self.launch_lines()[0])
        self.assertEqual(len(self.runner.browser._extra_args(True)), 3)

    def test_opt_in_file(self):
        self.assertFalse(self.cfg.no_sandbox_allowed())
        self.cfg.allow_no_sandbox_file.write_text("")
        self.assertTrue(self.cfg.no_sandbox_allowed())
        self.assertEqual(paths.ALLOW_NO_SANDBOX_FILE, paths.ETC_DIR / "allow-no-sandbox")

    def test_own_browser_cmdlines(self):
        proc = self.base / "proc"
        port = self.cfg.cdp_port
        # as seen on the VM: Chromium's title is one space-joined string
        joined = (f"/usr/lib/chromium/chromium --enable-x --remote-debugging-port={port} "
                  f"--user-data-dir=/home/b/.cybertron/chrome-profile --no-sandbox about:blank")
        samples = {
            "100": joined.encode() + b"\0",
            "101": f"/usr/lib/chromium/chromium\0--type=renderer\0--remote-debugging-port={port}\0--no-sandbox\0".encode(),
            "102": f"/usr/bin/chrome\0--remote-debugging-port={port + 1}\0--no-sandbox\0".encode(),
            "103": b"/bin/bash\0-lc\0echo\0",
        }
        for pid, cmdline in samples.items():
            (proc / pid).mkdir(parents=True)
            (proc / pid / "cmdline").write_bytes(cmdline)
        (proc / "self").mkdir()
        found = browser_mod.own_browser_cmdlines(port, str(proc))
        self.assertEqual(len(found), 1)
        self.assertIn("--no-sandbox", found[0])
        self.assertEqual(browser_mod.own_browser_cmdlines(port + 5, str(proc)), [])
        self.assertEqual(browser_mod.own_browser_cmdlines(port, str(proc / "missing")), [])

    def test_detect_from_command_line(self):
        b = self.runner.browser
        port = f"--remote-debugging-port={self.cfg.cdp_port}"
        with mock.patch.object(browser_mod, "own_browser_cmdlines", return_value=[["chromium", port, "--no-sandbox"]]):
            self.assertEqual(b._detect_sandbox(launched=False), "off")
            self.assertEqual(b.sandbox_status(), "off")
            self.assertIn("without its sandbox", b.problem)
        with mock.patch.object(browser_mod, "own_browser_cmdlines", return_value=[["chromium", port]]):
            self.assertEqual(b.sandbox_status(), "on")
            self.assertEqual(b.problem, "")
        with mock.patch.object(browser_mod, "own_browser_cmdlines", return_value=[]):
            self.assertEqual(b._detect_sandbox(launched=False), "unknown")
            b._launched_no_sandbox = True
            self.assertEqual(b._detect_sandbox(launched=True), "off")


# ---- #26: output pipe held by background children --------------------------------------------------
class DrainTests(Base):
    async def test_background_writer_is_not_frozen(self):
        marker = self.home / "marker"
        r = await self.tool("shell_exec", command=(
            f"(sleep 1.2; head -c 1500000 /dev/zero | tr '\\0' 'x'; echo ok > {marker}) &\necho started"))
        self.assertTrue(r.ok, r.text)
        self.assertIn("started", r.text)
        self.assertTrue(r.meta.get("background_output"))
        self.assertIn("still running in the background", r.text)
        self.assertEqual(len(self.runner.shell._drains), 1)
        for _ in range(100):
            if marker.exists() and not self.runner.shell._drains:
                break
            await asyncio.sleep(0.05)
        self.assertTrue(marker.exists(), "background child blocked on the unread output pipe")
        self.assertEqual(self.runner.shell._drains, [], "drain must end and close the pipe at EOF")
        # the late output went to the transcript, not into the void
        logs = b"".join(q.read_bytes() for q in self.cfg.state_dir.glob("terminal.log*"))
        self.assertIn(b"xxxxxxxx", logs)

    async def test_plain_command_leaves_nothing_open(self):
        r = await self.tool("shell_exec", command="echo hi")
        self.assertNotIn("background_output", r.meta)
        self.assertEqual(self.runner.shell._drains, [])

    async def test_drains_are_capped_and_closed_on_shutdown(self):
        with mock.patch.object(shell_mod, "MAX_DETACHED_DRAINS", 2):
            for _ in range(3):
                await self.tool("shell_exec", command="sleep 20 &")
            self.assertEqual(len(self.runner.shell._drains), 2)
        await self.runner.shell.close()
        self.assertEqual(self.runner.shell._drains, [])
        await self.tool("shell_exec", command="pkill -f 'sleep 20' || true")


# ---- #30: jobs survive a daemon restart ------------------------------------------------------------
class JobSurvivalTests(Base):
    async def test_job_survives_close_and_is_managed_by_next_daemon(self):
        r = await self.tool("shell_background", command="trap '' TERM; echo up; sleep 60")
        job_id, pid = r.meta["job_id"], r.meta["pid"]
        record = json.loads((self.cfg.jobs_dir / f"{job_id}.json").read_text())
        self.assertEqual(record["pgid"], pid)
        self.assertEqual(stat.S_IMODE((self.cfg.jobs_dir / f"{job_id}.json").stat().st_mode), 0o600)
        await asyncio.sleep(0.4)
        await self.runner.shell.close()
        await self.runner.shell.close()                          # idempotent
        await asyncio.sleep(0.3)
        os.killpg(pid, 0)                                        # still alive: close() spared it

        later = ShellManager(self.cfg)                           # "programd after the restart"
        r = await later.job(job_id, "read")
        self.assertTrue(r.meta["running"], r.text)
        self.assertIn("still running", r.text)
        self.assertIn("up", r.text)
        t0 = time.monotonic()
        r = await later.job(job_id, "kill")                      # ignores TERM -> needs SIGKILL
        self.assertIn("killed", r.text)
        self.assertLess(time.monotonic() - t0, 8)
        for _ in range(40):
            if not shell_mod.group_alive(pid):
                break
            await asyncio.sleep(0.05)
        self.assertFalse(shell_mod.group_alive(pid))
        r = await later.job(job_id, "read")
        self.assertFalse(r.meta["running"])
        self.assertIn("finished", r.text)
        self.assertFalse((self.cfg.jobs_dir / f"{job_id}.json").exists())

    async def test_untrusted_record_is_never_signalled(self):
        later = ShellManager(self.cfg)
        for n, pgid in enumerate((0, 1, -5, os.getpid(), os.getpgrp(), "12", True, 2 ** 40)):
            job_id = f"ab{n:04x}"
            (self.cfg.jobs_dir / f"{job_id}.json").write_text(json.dumps({"pgid": pgid}))
            with mock.patch.object(shell_mod.os, "killpg", side_effect=AssertionError("signalled")):
                r = await later.job(job_id, "kill")
            self.assertFalse(r.meta["running"])
        (self.cfg.jobs_dir / "abcdef.json").write_text("not json")
        self.assertFalse((await later.job("abcdef", "read")).meta["running"])

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs /proc")
    async def test_recycled_pid_is_not_taken_for_the_job(self):
        self.assertTrue(shell_mod.group_alive(os.getppid()) in (True, False))
        mine = shell_mod._start_ticks(os.getpid())
        self.assertIsInstance(mine, int)
        proc = await asyncio.create_subprocess_exec("sleep", "5", start_new_session=True)
        try:
            self.assertTrue(shell_mod.group_alive(proc.pid, shell_mod._start_ticks(proc.pid)))
            self.assertFalse(shell_mod.group_alive(proc.pid, 1))     # other start time: impostor
        finally:
            proc.kill()
            await proc.wait()

    async def test_foreground_commands_are_stopped_on_close(self):
        marker = self.home / "survived"
        task = asyncio.create_task(self.runner.run("fg", "shell_exec", {
            "command": f"trap '' TERM; sleep 4; touch {marker}"}))
        await asyncio.sleep(0.5)
        t0 = time.monotonic()
        await self.runner.shell.close()
        r = await asyncio.wait_for(task, 8)
        self.assertLess(time.monotonic() - t0, 4)
        self.assertFalse(r.ok)
        await asyncio.sleep(4)
        self.assertFalse(marker.exists(), "a TERM-ignoring foreground command outlived the daemon")


# ---- #27 / #33: desktop click and cancellation of screen tools ------------------------------------
FAKE_XDOTOOL = """echo "$$ $@" >> "{log}"
if [ "$1" = type ]; then cat > /dev/null; sleep 30; fi
exit 0
"""


class DesktopTests(Base):
    cfg_over = {"display": ":99"}

    def setUp(self):
        super().setUp()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.xlog = self.base / "xdotool.log"
        write_script(self.bin / "xdotool", FAKE_XDOTOOL.format(log=self.xlog))
        patcher = mock.patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def calls(self):
        return [line.split(" ", 1) for line in self.xlog.read_text().splitlines()] if self.xlog.exists() else []

    async def test_click_does_not_use_sync(self):
        for _ in range(2):                                    # same spot twice in a row
            r = await self.tool("desktop_click", x=300, y=300)
            self.assertTrue(r.ok, r.text)
        r = await self.tool("desktop_click", x=5, y=6, button="right", double=True)
        argvs = [c[1] for c in self.calls()]
        self.assertEqual(argvs[0], "mousemove 300 300 sleep 0.05 click 1")
        self.assertEqual(argvs[1], argvs[0])
        self.assertEqual(argvs[2], "mousemove 5 6 sleep 0.05 click --repeat 2 --delay 90 3")
        self.assertFalse(any("--sync" in a for a in argvs))

    async def test_cancel_stops_typing(self):
        task = asyncio.create_task(self.runner.run("t1", "desktop_type", {"text": "hello\nworld"}))
        for _ in range(100):
            if any(c[1].startswith("type") for c in self.calls()):
                break
            await asyncio.sleep(0.05)
        pid = int(next(c[0] for c in self.calls() if c[1].startswith("type")))
        t0 = time.monotonic()
        self.assertTrue(await self.runner.cancel("t1"))
        r = await asyncio.wait_for(task, 5)                   # a normal result, not CancelledError
        self.assertLess(time.monotonic() - t0, 4)
        self.assertFalse(r.ok)
        self.assertTrue(r.meta.get("cancelled"))
        self.assertIn("cancelled", r.text)
        with self.assertRaises(ProcessLookupError):
            os.killpg(pid, 0)                                 # xdotool and its children are gone
        self.assertTrue(any(c[1].startswith("keyup Shift_L") for c in self.calls()),
                        "held modifiers must be released after an interrupted type")
        self.assertFalse(await self.runner.cancel("t1"))      # nothing left to cancel
        self.assertEqual(self.runner._active, {})

    async def test_file_tools_are_not_cancellable(self):
        gate = asyncio.Event()

        async def slow_dispatch(call_id, name, a):
            await gate.wait()
            return await ToolRunner._dispatch(self.runner, call_id, name, a)

        with mock.patch.object(self.runner, "_dispatch", slow_dispatch):
            task = asyncio.create_task(self.runner.run("f1", "file_write", {"path": "a.txt", "content": "x"}))
            await asyncio.sleep(0.05)
            self.assertFalse(await self.runner.cancel("f1"))
            gate.set()
            r = await task
        self.assertTrue(r.ok)

    async def test_outer_cancellation_still_propagates(self):
        task = asyncio.create_task(self.runner.run("t2", "desktop_type", {"text": "abc"}))
        await asyncio.sleep(0.4)
        task.cancel()                                         # e.g. daemon shutdown, not /v1/cancel
        with self.assertRaises(asyncio.CancelledError):
            await task


class CancelOverHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        self.cfg = make_config(self.base, display=":99")
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        write_script(bin_dir / "xdotool", FAKE_XDOTOOL.format(log=self.base / "x.log"))
        patcher = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)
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
        shutil.rmtree(self.base, ignore_errors=True)

    async def test_cancel_screen_tool_returns_clean_json(self):
        async def call():
            async with self.http.post("http://programd/v1/tool", json={
                    "call_id": "typing", "name": "desktop_type", "args": {"text": "x" * 500}}) as r:
                return r.status, await r.json()

        task = asyncio.create_task(call())
        await asyncio.sleep(0.6)
        async with self.http.post("http://programd/v1/cancel", json={"call_id": "typing"}) as r:
            self.assertEqual(await r.json(), {"ok": True, "cancelled": True})
        status, data = await asyncio.wait_for(task, 5)
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertTrue(data["meta"]["cancelled"])
        async with self.http.post("http://programd/v1/cancel", json={"call_id": "typing"}) as r:
            self.assertEqual(await r.json(), {"ok": True, "cancelled": False})

    async def test_health_reports_sandbox(self):
        async with self.http.get("http://programd/v1/health") as r:
            data = await r.json()
        self.assertEqual(data["browser"], "down")
        self.assertIn(data["browser_sandbox"], ("on", "off", "unknown"))


# ---- #29: atomic write ------------------------------------------------------------------------------
class AtomicWriteTests(Base):
    def leftovers(self, directory: Path):
        return [q.name for q in directory.iterdir() if ".ct-" in q.name]

    async def test_disk_full_leaves_the_file_alone(self):
        target = self.home / "conf.txt"
        target.write_text("precious = 1\n" * 50)
        before = target.read_bytes()
        for failing in ("fsync", "write"):
            if failing == "fsync":
                patch = mock.patch.object(files_mod.os, "fsync", side_effect=OSError(errno.ENOSPC, "No space left on device"))
            else:
                real_fdopen = os.fdopen

                def fdopen(fd, *a, **kw):
                    fh = real_fdopen(fd, *a, **kw)
                    if "w" in (a[0] if a else kw.get("mode", "")):
                        return _FailingWriter(fh)
                    return fh
                patch = mock.patch.object(files_mod.os, "fdopen", fdopen)
            with patch:
                r = await self.tool("file_edit", path=str(target), old="precious = 1", new="x", replace_all=True)
                self.assertFalse(r.ok, failing)
                self.assertIn("No space left", r.text)
                r = await self.tool("file_write", path=str(target), content="new")
                self.assertFalse(r.ok, failing)
            self.assertEqual(target.read_bytes(), before, f"{failing}: original was damaged")
            self.assertEqual(self.leftovers(self.home), [])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory modes")
    async def test_read_only_directory_still_falls_back_in_place(self):
        d = self.home / "ro"
        d.mkdir()
        target = d / "f.txt"
        target.write_text("alpha\n")
        os.chmod(d, 0o555)
        try:
            r = await self.tool("file_edit", path=str(target), old="alpha", new="beta")
            self.assertTrue(r.ok, r.text)
            self.assertEqual(target.read_text(), "beta\n")
            # ...and when that in-place write fails, the old content is put back
            real_fdopen = os.fdopen

            def fdopen(fd, *a, **kw):
                fh = real_fdopen(fd, *a, **kw)
                return _FailingWriter(fh, fail_only=b"gamma\n") if "w" in (a[0] if a else "") else fh
            with mock.patch.object(files_mod.os, "fdopen", fdopen):
                r = await self.tool("file_edit", path=str(target), old="beta", new="gamma")
            self.assertFalse(r.ok)
            self.assertIn("restored", r.text)
            self.assertEqual(target.read_text(), "beta\n")
        finally:
            os.chmod(d, 0o755)

    async def test_mode_and_new_file(self):
        secret = self.home / "secret"
        secret.write_text("k\n")
        os.chmod(secret, 0o600)
        self.assertTrue((await self.tool("file_write", path=str(secret), content="k2\n")).ok)
        self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)
        self.assertTrue((await self.tool("file_write", path="fresh.txt", content="n")).ok)
        umask = os.umask(0)
        os.umask(umask)
        self.assertEqual(stat.S_IMODE((self.home / "fresh.txt").stat().st_mode), 0o666 & ~umask)


class _FailingWriter:
    """File object whose write() fails like a full disk."""

    def __init__(self, fh, fail_only: bytes | None = None):
        self._fh = fh
        self._fail_only = fail_only

    def write(self, data):
        if self._fail_only is None or data == self._fail_only:
            raise OSError(errno.ENOSPC, "No space left on device")
        return self._fh.write(data)

    def __getattr__(self, name):
        return getattr(self._fh, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._fh.close()


# ---- #35: bounded reads -------------------------------------------------------------------------------
class BoundedFileTests(Base):
    async def test_fifo_returns_promptly(self):
        fifo = self.home / "pipe"
        os.mkfifo(fifo)
        t0 = time.monotonic()
        for name, args in (("file_read", {"path": str(fifo)}),
                           ("file_edit", {"path": str(fifo), "old": "a", "new": "b"}),
                           ("file_write", {"path": str(fifo), "content": "x"})):
            r = await asyncio.wait_for(self.runner.run("c", name, args), 5)
            self.assertFalse(r.ok, name)
            self.assertIn("not a regular file", r.text)
        self.assertLess(time.monotonic() - t0, 3)
        self.assertTrue(stat.S_ISFIFO(fifo.stat().st_mode))

    async def test_huge_single_line_is_not_loaded(self):
        big = self.home / "dump.json"
        with open(big, "wb") as fh:
            fh.write(b"first\n")
            fh.write(b"a" * (30 * 1024 * 1024))
            fh.write(b"\nlast line\n")
        seen: list[int] = []
        real = files_mod.FileTools._open_regular

        def spy(tools, p):
            fh, st = real(tools, p)
            return _ReadSpy(fh, seen), st

        with mock.patch.object(files_mod.FileTools, "_open_regular", spy):
            r = await self.tool("file_read", path=str(big))
        self.assertTrue(r.ok, r.text[:300])
        self.assertLessEqual(max(seen), 64 * 1024 + 2, "a whole line was read into memory")
        lines = r.text.splitlines()
        self.assertEqual(lines[1], "     1\tfirst")
        self.assertTrue(lines[2].startswith("     2\taaaa"))
        self.assertIn(f"[... line cut, {30 * 1024 * 1024 + 1} bytes]", lines[2])
        self.assertLess(len(lines[2]), 2200)
        self.assertEqual(lines[3], "     3\tlast line")
        r = await self.tool("file_read", path=str(big), offset=3, limit=1)
        self.assertIn("     3\tlast line", r.text)
        r = await self.tool("file_read", path=str(big), offset=9)
        self.assertIn("file has 3 lines", r.text)

    async def test_output_budget_and_crlf(self):
        f = self.home / "wide.txt"
        f.write_text("".join(f"{i} " + "y" * 1900 + "\r\n" for i in range(1, 3001)))
        r = await self.tool("file_read", path=str(f), limit=20000)
        self.assertTrue(r.meta["truncated"])
        self.assertLess(len(r.text), files_mod.READ_MAX_OUTPUT_CHARS + 10000)
        n = r.meta["lines"]
        self.assertIn(f"offset={n + 1}", r.text)
        self.assertNotIn("\r", r.text)

    async def test_edit_refuses_oversized_files(self):
        big = self.home / "big.txt"
        with open(big, "wb") as fh:
            fh.truncate(files_mod.WRITE_MAX_BYTES + 1)
        r = await self.tool("file_edit", path=str(big), old="a", new="b")
        self.assertFalse(r.ok)
        self.assertIn("larger than", r.text)
        small = self.home / "small.txt"
        small.write_text("a" * 1000)
        with mock.patch.object(files_mod, "WRITE_MAX_BYTES", 1500):
            r = await self.tool("file_edit", path=str(small), old="a", new="bb", replace_all=True)
        self.assertFalse(r.ok)
        self.assertIn("nothing was changed", r.text)
        self.assertEqual(small.read_text(), "a" * 1000)

    @unittest.skipUnless(os.path.exists("/proc/self/status"), "needs /proc")
    async def test_proc_files_still_readable(self):
        r = await self.tool("file_read", path="/proc/self/status")
        self.assertTrue(r.ok, r.text)
        self.assertIn("Name:", r.text)


class _ReadSpy:
    def __init__(self, fh, seen):
        self._fh, self._seen = fh, seen

    def readline(self, limit=-1):
        data = self._fh.readline(limit)
        self._seen.append(len(data))
        return data

    def __getattr__(self, name):
        return getattr(self._fh, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._fh.close()


# ---- #36: resource secrets ---------------------------------------------------------------------------
TRICKY = {
    "QUOTED": '"abc"', "SINGLE": "'x'", "PADDED": "  pad  ", "BACKSLASH": "a\\b\\n", "HASH": "a # b",
    "LEADHASH": "#notacomment", "EQUALS": "k=v=w", "NEL": "a\x85b", "LSEP": "a b", "TAB": "\tt\t",
    "EMPTY": "",
}


class SecretEnvTests(Base):
    def write_env(self, values: dict):
        self.cfg.env_file.write_bytes("".join(f"{k}={v}\n" for k, v in values.items()).encode("utf-8"))

    def test_values_are_verbatim(self):
        self.write_env(TRICKY)
        self.assertEqual(self.cfg.program_env_vars(), TRICKY)
        self.assertEqual(paths.parse_env_text_raw("A=1\r\n# c=d\n\nexport B=2\n=x\nnoequals\nC=\x00\n9X=1\n"),
                         {"A": "1"})
        self.assertEqual(paths.parse_env_file_raw(self.base / "missing"), {})
        # the .conf parser keeps its (intended) quote stripping
        conf = self.base / "x.conf"
        conf.write_text('GEOMETRY="1x1"\n')
        self.assertEqual(paths.parse_kv_file(conf), {"GEOMETRY": "1x1"})

    async def test_shell_sees_the_stored_value(self):
        self.write_env(TRICKY)
        r = await self.tool("shell_exec", command='printf "%s|%s|%s|%s" "$QUOTED" "$PADDED" "$BACKSLASH" "$HASH"')
        self.assertIn('"abc"|  pad  |a\\b\\n|a # b', r.text)

    def test_without_secrets_really_withholds_them(self):
        self.write_env({"CY_SECRET": "s3cr3t", "TOKEN": "t"})
        # as left behind by a unit that still has EnvironmentFile=<slug>.env
        with mock.patch.dict(os.environ, {"CY_SECRET": "mangled-by-systemd", "TOKEN": "t", "KEEP": "1"}):
            plain = self.cfg.child_env(with_secrets=False)
            self.assertNotIn("CY_SECRET", plain)
            self.assertNotIn("TOKEN", plain)
            self.assertEqual(plain["KEEP"], "1")
            self.assertEqual(self.cfg.child_env()["CY_SECRET"], "s3cr3t")
            self.assertEqual(self.runner.desktop._env().get("TOKEN"), None)

    def test_load_config_scrubs_inherited_copies(self):
        self.write_env({"CY_SECRET": "s3cr3t", "REMOVED_LATER": "x", "PATH": "/evil"})
        env = {"CY_SECRET": "stale", "REMOVED_LATER": "x", "CYBERTRON_PROGRAM_ENV_FILE": str(self.cfg.env_file),
               "CYBERTRON_PROGRAM_HOME": str(self.home)}
        with mock.patch.dict(os.environ, env):
            path_before = os.environ["PATH"]
            cfg = load_config("testprogram")
            self.assertNotIn("CY_SECRET", os.environ)
            self.assertEqual(os.environ["PATH"], path_before)
            self.assertEqual(cfg.inherited_secret_keys, frozenset({"CY_SECRET", "REMOVED_LATER"}))
            # a variable deleted from the file afterwards is gone for children too
            self.write_env({"CY_SECRET": "s3cr3t"})
            os.environ["REMOVED_LATER"] = "x"                    # e.g. re-exported by a wrapper
            self.assertNotIn("REMOVED_LATER", cfg.child_env())
            self.assertNotIn("REMOVED_LATER", cfg.child_env(with_secrets=False))
        self.assertIn("PATH", config_mod._PROTECTED_ENV)


if __name__ == "__main__":
    unittest.main()
