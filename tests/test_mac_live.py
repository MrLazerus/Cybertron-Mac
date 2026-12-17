"""Opt-in live test of the macOS launcher: a real, throw-away grid VM on this Mac.

Skipped unless CYBERTRON_LIVE_MAC=1 on an Apple silicon Mac with limactl. Run it with

    make test-mac-live

It installs a separate grid (its own CYBERTRON_HOME in a new folder under $HOME, a port other than
7717, a small VM), checks status, the UI and what the VM can see of the Mac, stops and starts it,
and always uninstalls it again, also when a step fails or the run is interrupted with Ctrl-C
(press it once and wait: the clean-up takes up to a few minutes). If uninstall fails, the VM is
stopped and deleted with the Lima the launcher itself used, processes still running from the
throw-away home are ended, and only then is the home removed. A real installation (~/.cybertron)
is never touched. Takes about 3 to 10 minutes (the Ubuntu image comes from Lima's download cache
after the first time).

    CYBERTRON_LIVE_PARENT   folder for the throw-away home (default $HOME; keep it short: Lima's
                            sockets live inside it and macOS allows 104 characters for those)
    CYBERTRON_LIVE_PORT     the UI port (default 7737; 7717 is refused)
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "mac" / "cybertron"
LIMACTL = shutil.which("limactl") or next((p for p in ("/opt/homebrew/bin/limactl", "/usr/local/bin/limactl")
                                           if os.access(p, os.X_OK)), None)
ENABLED = os.environ.get("CYBERTRON_LIVE_MAC") == "1"
APPLE_SILICON = sys.platform == "darwin" and platform.machine() == "arm64"
PORT = int(os.environ.get("CYBERTRON_LIVE_PORT") or 7737)


def launcher_limactl(home: Path) -> str | None:
    """The limactl the launcher used for this home: the one in its config (``LIMACTL=``), else its
    private copy (``lima-dist``), else the one found on PATH."""
    try:
        for line in (home / "config").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("LIMACTL="):
                path = line.split("=", 1)[1].strip().strip("'\"")
                if path.startswith("/") and os.access(path, os.X_OK):
                    return path
    except OSError:
        pass
    private = home / "lima-dist" / "bin" / "limactl"
    if os.access(str(private), os.X_OK):
        return str(private)
    return LIMACTL


def processes_using(home: Path) -> list[int]:
    """Pids whose command line names the throw-away home (it is a unique temp folder)."""
    out = subprocess.run(["pgrep", "-f", str(home)], capture_output=True, text=True).stdout.split()
    return [int(p) for p in out if p.isdigit() and int(p) != os.getpid()]


def end_processes(home: Path, wait: float = 20.0) -> list[int]:
    """SIGTERM, then SIGKILL, what still runs from ``home`` (a Lima host agent, the VM).
    Returns the pids that would not end."""
    pids = processes_using(home)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            pids = processes_using(home)
            if not pids:
                return []
            time.sleep(0.5)
    return processes_using(home)


def teardown(home: Path, env: dict, cli: Path = CLI, timeout: int = 600) -> list[str]:
    """Remove a throw-away grid whatever state it is in. Returns what went wrong (empty: all gone)."""
    problems: list[str] = []
    if not home.exists():
        return problems
    proc = subprocess.run(["/bin/bash", str(cli), "uninstall", "--yes"], env=env, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=timeout)
    if proc.returncode != 0:
        problems.append("uninstall failed (%d): %s" % (proc.returncode, (proc.stdout + proc.stderr)[-1500:]))
        limactl = launcher_limactl(home)
        if (home / "lima" / "cybertron").exists() and limactl:
            lima_env = dict(env, LIMA_HOME=str(home / "lima"))
            for verb in ("stop", "delete"):
                subprocess.run([limactl, verb, "--force", "cybertron"], env=lima_env, capture_output=True,
                               timeout=300)
    left = end_processes(home)
    if left:
        problems.append("processes still use %s and would not end: %s (the folder was kept)" % (home, left))
    else:
        shutil.rmtree(home, ignore_errors=True)
        if home.exists():
            problems.append("the throw-away home is still there: %s" % home)
    return problems


def no_proxy_get(url, timeout=5):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


@unittest.skipUnless(ENABLED, "live Mac test: set CYBERTRON_LIVE_MAC=1 (or run make test-mac-live)")
@unittest.skipUnless(APPLE_SILICON, "needs an Apple silicon Mac")
@unittest.skipUnless(LIMACTL, "needs limactl")
class TestMacLive(unittest.TestCase):
    def setUp(self):
        # Set before anything can fail, so the clean-up always has what it needs.
        self.home = None
        self.timings = []
        self.outside_before = None
        self.cleaned = False
        self.assertNotEqual(PORT, 7717, "the live test never uses the default port")
        parent = Path(os.environ.get("CYBERTRON_LIVE_PARENT") or os.path.expanduser("~"))
        sock = parent / ".ctl-XXXXXXXX" / "lima" / "cybertron" / "ssh.sock.0123456789abcdef"
        self.assertLess(len(str(sock)), 104, "CYBERTRON_LIVE_PARENT is too long for Lima's sockets")
        self.outside_before = self.outside()
        self.home = Path(tempfile.mkdtemp(prefix=".ctl-", dir=str(parent)))
        self.addCleanup(self.cleanup)
        self.assertNotEqual(self.home.resolve(), (Path.home() / ".cybertron").resolve())
        self.env = {
            "HOME": str(Path.home()),
            "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % os.path.dirname(LIMACTL),
            "CYBERTRON_HOME": str(self.home),
            "CYBERTRON_NO_OPEN": "1",
            "TERM": "dumb",
        }

    def run(self, result=None):
        # unittest skips its clean-ups on KeyboardInterrupt; a VM must never be left running.
        try:
            return super().run(result)
        except BaseException:
            if self.home is not None and not self.cleaned:
                sys.stderr.write("\nlive Mac test interrupted: removing the throw-away grid, please wait\n")
                self.cleanup()
            raise

    @staticmethod
    def outside():
        """What a separate home must never touch: the real app, ~/.lima, a LaunchAgent of its own."""
        out = []
        for path in (Path.home() / "Applications" / "Cybertron.app", Path.home() / ".lima"):
            out.append((str(path), path.stat().st_mtime if path.exists() else None))
        out.append(sorted(p.name for p in (Path.home() / "Library" / "LaunchAgents").glob("*cybertron.grid.ctl-*")))
        return out

    def cli(self, *args, timeout=600, check=True):
        started = time.monotonic()
        proc = subprocess.run(["/bin/bash", str(CLI)] + list(args), env=self.env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=timeout)
        self.timings.append((" ".join(args[:1]), time.monotonic() - started))
        if check:
            self.assertEqual(proc.returncode, 0, "%s:\n%s\n%s" % (" ".join(args), proc.stdout[-3000:], proc.stderr[-3000:]))
        return proc

    def status(self):
        proc = self.cli("status", "--json", check=False)
        return json.loads(proc.stdout)

    def cleanup(self):
        """Always: uninstall; if that fails, stop and delete the VM with the launcher's own Lima,
        end what still runs from the home, then remove it."""
        if self.cleaned or self.home is None:
            return
        self.cleaned = True
        problems = teardown(self.home, self.env)
        total = sum(t for _, t in self.timings)
        sys.stderr.write("\nlive Mac test: %s; total %.0f s\n" % (
            ", ".join("%s %.0f s" % (name, t) for name, t in self.timings), total))
        assert not problems, "; ".join(problems)
        if self.outside_before is not None:
            assert self.outside() == self.outside_before, "something outside the throw-away home changed"

    def test_install_status_isolation_stop_start_uninstall(self):
        proc = self.cli("install", "--port", str(PORT), "--cpus", "2", "--memory", "4", "--disk", "20",
                        "--no-open", "--yes", timeout=1800)
        self.assertIn("Cybertron is ready", proc.stdout)
        self.assertTrue((self.home / "Applications" / "Cybertron.app").is_dir())
        self.assertEqual(self.outside(), self.outside_before, "the install wrote outside its home")

        st = self.status()
        self.assertEqual((st["installed"], st["state"], st["ui"], st["port"]), (True, "Running", True, PORT), st)
        self.assertEqual((st["cpus"], st["memory_gb"], st["disk_gb"]), (2, 4, 20), st)
        code, body = no_proxy_get("http://127.0.0.1:%d/api/auth" % PORT)
        self.assertEqual(code, 200)
        self.assertIn('"auth"', body)

        # What the VM sees of the Mac: no shared folders of any kind ...
        mounts = self.cli("shell", "cat", "/proc/mounts").stdout
        for kind in (" virtiofs ", " 9p ", "sshfs", " fuse.", "/Users"):
            self.assertNotIn(kind, mounts)
        # ... and not the Mac's loopback: the UI listens on the Mac's 127.0.0.1:PORT, but the
        # host address 192.168.5.2 does not lead there (hostLoopback is off).
        proc = self.cli("shell", "curl", "-sS", "-m", "8", "-o", "/dev/null", "--noproxy", "*",
                        "http://192.168.5.2:%d/api/auth" % PORT, check=False)
        self.assertNotEqual(proc.returncode, 0, "the VM reached the Mac's loopback: %s" % proc.stdout)
        # the only port forward is the UI
        forwards = subprocess.run([LIMACTL, "list", "--format", "{{json .Config.PortForwards}}", "cybertron"],
                                  env=dict(self.env, LIMA_HOME=str(self.home / "lima")), capture_output=True,
                                  text=True, timeout=60).stdout
        rules = json.loads(forwards)
        self.assertEqual(rules[0].get("hostPort"), PORT)
        self.assertTrue(all(r.get("ignore") for r in rules[1:]), rules)

        self.cli("stop")
        self.assertEqual(self.status()["state"], "Stopped")
        with self.assertRaises(OSError):
            no_proxy_get("http://127.0.0.1:%d/api/auth" % PORT, timeout=3)

        self.cli("start", "--no-open")
        st = self.status()
        self.assertEqual((st["state"], st["ui"]), ("Running", True), st)


class TeardownTests(unittest.TestCase):
    """The clean-up of the live test, without a VM (runs everywhere)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl-teardown-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / ".ctl-test"
        (self.home / "lima" / "cybertron").mkdir(parents=True)
        self.log = self.tmp / "calls"
        self.cli = self.tmp / "cli.sh"
        self.cli.write_text("#!/bin/bash\necho \"cli $*\" >> '%s'\nexit 1\n" % self.log)
        self.limactl = self.tmp / "own-lima" / "bin" / "limactl"
        self.limactl.parent.mkdir(parents=True)
        self.limactl.write_text("#!/bin/bash\necho \"limactl $* LIMA_HOME=$LIMA_HOME\" >> '%s'\n" % self.log)
        self.limactl.chmod(0o755)

    def test_the_launchers_own_lima_is_used_and_stray_processes_are_ended(self):
        (self.home / "config").write_text("PORT=7737\nLIMACTL=%s\n" % self.limactl)
        # stands in for a Lima host agent still running from the home
        stray = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(self.home / "lima" / "cybertron" / "ha")])
        self.addCleanup(stray.kill)
        problems = teardown(self.home, {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp)}, cli=self.cli, timeout=30)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("uninstall failed", problems[0])
        calls = self.log.read_text().splitlines()
        self.assertEqual(calls[0], "cli uninstall --yes")
        self.assertEqual(calls[1:], ["limactl stop --force cybertron LIMA_HOME=%s" % (self.home / "lima"),
                                     "limactl delete --force cybertron LIMA_HOME=%s" % (self.home / "lima")])
        self.assertIsNotNone(stray.poll())
        self.assertFalse(self.home.exists())

    def test_private_lima_copy_without_config(self):
        private = self.home / "lima-dist" / "bin" / "limactl"
        private.parent.mkdir(parents=True)
        shutil.copy(self.limactl, private)
        self.assertEqual(launcher_limactl(self.home), str(private))
        (self.home / "config").write_text("LIMACTL=relative/limactl\n")      # not usable: ignored
        self.assertEqual(launcher_limactl(self.home), str(private))

    def test_a_home_still_in_use_is_kept(self):
        with unittest.mock.patch(__name__ + ".end_processes", return_value=[4242]):
            problems = teardown(self.home, {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp)}, cli=self.cli, timeout=30)
        self.assertTrue(any("would not end" in p for p in problems), problems)
        self.assertTrue(self.home.exists())

    def test_ctrl_c_still_cleans_up(self):
        """unittest runs no clean-ups on KeyboardInterrupt: TestMacLive.run does it itself."""
        seen = []

        class Interrupted(TestMacLive):
            __unittest_skip__ = False

            def setUp(inner):
                inner.home, inner.cleaned, inner.timings, inner.outside_before = self.home, False, [], None

            def cleanup(inner):
                seen.append(inner.home)
                inner.cleaned = True

            def test_install_status_isolation_stop_start_uninstall(inner):
                raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            Interrupted("test_install_status_isolation_stop_start_uninstall").run(unittest.TestResult())
        self.assertEqual(seen, [self.home])

    def test_nothing_to_do(self):
        self.assertEqual(teardown(self.tmp / "gone", {}), [])


if __name__ == "__main__":
    unittest.main()
