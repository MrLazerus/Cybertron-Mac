#!/usr/bin/env python3
"""A grid to click through Settings > Updates in a browser, without a VM and without GitHub.

    .venv/bin/python tests/play_upgrade.py [--port 7718] [--auth none|password] [--folder NEW-FOLDER]

It is the machine of the updater's tests (update_support.py) in real time: the real updater and the real update
commands of gridctl work on a grid 0.2.0 in a temporary folder, the server is a real process that is stopped and
started as systemd would do it, and the release 0.3.0 is made on the spot and signed with a throw-away key. Programs
are simulated as in ``make run-fake``, and answer through scripts/mock_llm.py ("!slow 60" keeps one busy).

What happens is chosen with two files in the folder:

    scenario    policy=off|on  release=newer|same|none|expired|manual|unreachable|tampered
                upgrade=works|old-updater-stays|fails|goes-back|goes-back-badly|breaks-off
                (words in any order; what is missing is the first one of its list)
    do          restart (the server), boot (the machine), recover (what the UI offers), reset (a new grid 0.2.0), quit

The folder is removed at the end. This is a tool for the development; nothing installs it.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
for part in ("common", "server", "programd", "scripts", "tests"):
    sys.path.insert(0, str(REPO / part))

import update_support as U  # noqa: E402
from release_support import Key, encode, manifest_for  # noqa: E402

CHOICES = {
    "policy": ("off", "on"),
    "release": ("newer", "same", "none", "expired", "manual", "unreachable", "tampered"),
    "upgrade": ("works", "old-updater-stays", "fails", "goes-back", "goes-back-badly", "breaks-off"),
}
NOTES = """What is new

- Programs start faster.
- Settings has a page for upgrades.
- Fixed: <b>this line</b> has HTML in it, and is shown as it was written.

Before you upgrade

Nothing to do. Programs, their files and your settings are kept.
"""
STEP_SECONDS = 2.5      # longer than the page takes between two looks
COMMIT = "4d1f0a7be2c95d1c8a3b6e7f90123456789abcde"


def scenario(folder: Path) -> dict[str, str]:
    chosen = {name: values[0] for name, values in CHOICES.items()}
    with contextlib.suppress(OSError):
        for word in (folder / "scenario").read_text().split():
            name, _, value = word.partition("=")
            if value in CHOICES.get(name, ()):
                chosen[name] = value
            else:
                print("play_upgrade: not understood: %s" % word, file=sys.stderr)
    return chosen


def record(root: Path, version: str) -> None:
    """VERSION.json as an installation writes it."""
    path = root / "opt/cybertron/VERSION.json"
    U.put(path.with_name("VERSION.new"), json.dumps({
        "schema": 1, "edition": "mac", "version": version, "commit": COMMIT, "source": "release", "released_at": None,
        "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "launcher": {"kind": "mac", "version": "0.2.0"}}))
    os.replace(path.with_name("VERSION.new"), path)


# --- the server process ---------------------------------------------------------------------------

def serve(folder: Path, root: Path, port: int) -> int:
    import cybertron
    cybertron.__version__ = version = json.loads((root / "opt/cybertron/VERSION.json").read_text())["version"]
    if scenario(folder)["upgrade"].startswith("goes-back") and version == U.NEW:
        print("play_upgrade: this version does not start", file=sys.stderr)
        return 1
    from cybertron import __main__ as program, api_update
    from cybertron.gridctl import FakeBackend, GridctlError
    from cybertron_common import release

    gridctl = U.load_script(REPO / "vm/gridctl", "gridctl_of_the_playground", GRIDCTL_ROOT=str(root))
    fake = FakeBackend()
    api_update.SILENT_SECONDS = 15.0

    class Backend:
        async def run(self, cmd, args, stdin):
            if not cmd.startswith("update-"):
                return await fake.run(cmd, args, stdin)
            try:
                return gridctl.dispatch(cmd, list(args))
            except (gridctl.GridError, gridctl.UsageError) as exc:
                raise GridctlError("gridctl %s failed: %s" % (cmd, exc))

    def fetch(identity, signers):
        time.sleep(0.7)
        offered = scenario(folder)["release"]
        if offered == "unreachable":        # the real code, on a machine without the internet
            failure = socket.gaierror(-3, "Temporary failure in name resolution")
            with mock.patch.object(release, "_dial", side_effect=failure):
                return release.fetch_latest(identity, signers)
        if offered == "none":
            raise release.ReleaseError("none", "There is no release that can be installed from the web yet.")
        source = folder / "releases" / ("newer" if offered == "tampered" else offered)
        raw = (source / "manifest.json").read_bytes()
        if offered == "tampered":
            raw = raw.replace(b"Programs start faster", b"Programs start fastest")
        return release.open_release(raw, [(source / "manifest.sig").read_bytes()], signers, identity)

    async def units_active() -> bool:
        return (folder / "updater-at-work").exists()

    create_app = program.create_app

    def connected(**options):
        app = create_app(**options)
        updates = app["ctx"].updates
        updates.folder = root / "var/lib/cybertron-update"
        updates.version_file = root / "opt/cybertron/VERSION.json"
        updates.identity_file = root / "opt/cybertron/vm/release.json"
        updates.signers_file = root / "usr/local/lib/cybertron-update/current/release-signers"
        updates.layout_file = root / "etc/cybertron/layout"
        updates.proc = root / "proc"
        updates.fetch, updates.units_active, updates.platform = fetch, units_active, lambda: "lima"
        app["ctx"].gridctl.backend = Backend()
        return app

    program.create_app = connected
    return program.main(["--port", str(port)])


# --- the machine ------------------------------------------------------------------------------------

class Live(U.Machine):
    """In real time, with a real server."""

    def __init__(self, root: Path, release: U.Release, folder: Path, options: argparse.Namespace):
        super().__init__(root, release)
        self.folder, self.options = folder, options
        self.server: subprocess.Popen | None = None
        self.step = lambda: time.sleep(0.05)
        self.before_restart = lambda: record(root, self.version())
        self.module.STAY_SECONDS, self.module.ANSWER_SECONDS, self.module.BEAT_SECONDS = 2, 12, 2
        self.provision_output = {U.NEW: ["Checking this machine", "Installing packages", "Copying Cybertron 0.3.0"]}

    def now(self):
        return datetime.now(timezone.utc)

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

    def updater(self):
        class Slow(self.module.Updater):
            def enter(self, state):
                super().enter(state)
                time.sleep(STEP_SECONDS)

        return Slow(self)

    def fetch_tarball(self, *arguments):
        time.sleep(STEP_SECONDS)
        super().fetch_tarball(*arguments)

    def provision(self, tree, options, seconds, line):
        def slowly(text):
            line(re.sub(r"a warning of .*", "The clock of this machine is not synchronized.", text))
            time.sleep(0.8)

        return super().provision(tree, options, seconds, slowly)

    def answer(self, host, port):
        return self.module.Machine.answer(self, "127.0.0.1", self.options.port)

    ANSWER_LIMIT = 5

    def command(self, verb, *names):
        if verb in ("stop", "restart") and "cybertron.service" in names:
            self.end_server()
        return super().command(verb, *names)

    def unit(self, name):
        if name == "cybertron.service" and self.units[name] == "active" and self.server and self.server.poll() is not None:
            self.units[name] = "activating"     # systemd starts it again and again
        return super().unit(name)

    def start_server(self):
        self.end_server()
        with contextlib.suppress(FileNotFoundError):
            if self.status().get("database") == "restoring":
                return "activating"
        self.server = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--folder", str(self.folder), "--serve", str(self.root),
             "--port", str(self.options.port)],
            env={**os.environ, "CYBERTRON_FAKE": "1", "CYBERTRON_FAKE_MCP": "1", "CYBERTRON_ROOT": str(REPO),
                 "CYBERTRON_ETC": str(self.root / "etc/cybertron"), "CYBERTRON_RUN": str(self.folder / "run"),
                 "CYBERTRON_DATA": str(self.root / "var/lib/cybertron"), "CYBERTRON_BIND": "127.0.0.1",
                 "CYBERTRON_AUTH": self.options.auth})
        return "active"

    def end_server(self):
        if self.server is not None:
            self.server.terminate()
            try:
                self.server.wait(15)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait()
            self.server = None


class Playground:
    def __init__(self, folder: Path, options: argparse.Namespace):
        self.folder, self.options = folder, options
        self.grid, self.other_key = U.Grid(folder), Key(folder, "other")
        now = datetime.now(timezone.utc).replace(microsecond=0)

        def dated(released: int, expires: int, **changes):
            return {"released_at": (now + timedelta(days=released)).strftime("%Y-%m-%dT%H:%M:%SZ"), "notes": NOTES,
                    "expires_at": (now + timedelta(days=expires)).strftime("%Y-%m-%dT%H:%M:%SZ"), **changes}

        self.release = U.Release(self.grid.key, self.grid.tree, **dated(-2, 88))
        offers = {
            "newer": self.release.manifest,
            "same": manifest_for(b"not needed", U.OLD, **dated(-40, 50)),
            "expired": manifest_for(b"not needed", U.NEW, **dated(-100, -10)),
            "manual": manifest_for(b"not needed", U.NEW, **dated(-2, 88, manual=True, manual_reason="it needs a newer Ubuntu.")),
        }
        for name, manifest in offers.items():
            target = folder / "releases" / name
            target.mkdir(parents=True)
            (target / "manifest.json").write_bytes(encode(manifest))
            (target / "manifest.sig").write_bytes(self.grid.key.sign(encode(manifest)))
        self.count = self.boots = 0
        self.machine = self.new_machine()

    def new_machine(self) -> Live:
        self.count += 1
        root = self.folder / ("grid%d" % self.count)
        shutil.copytree(self.grid.template, root, symlinks=True)
        record(root, U.OLD)
        U.put(root / "proc/1/stat", "1 (init) S %s 7 0\n" % " ".join(["0"] * 18))
        with contextlib.closing(U.Database(root / "var/lib/cybertron/grid.db")) as database:
            database.x("INSERT INTO providers(name, base_url, api_key, model, headers, verify_tls, vision, context_tokens, "
                       "max_output_tokens, extra_body, is_default) VALUES('Mock', ?, 'none', 'mock-1', '{}', 1, 0, 64000, 4096, "
                       "'{}', 1)", ("http://127.0.0.1:%d/v1" % self.options.mock_port,))
            database.x("DELETE FROM messages")
            database.x("UPDATE programs SET role = 'Researcher', color = 'cyan'")
            database.x("INSERT INTO programs(slug, name, role, color, display) VALUES('ada', 'Ada', 'Writer', 'orange', 11)")
            database.x("UPDATE programs SET approval_mode = 'auto', allowed_tools = '[]', allow_sudo = 0, allow_internet = 1, "
                       "max_steps = 80, paused = 0, created_at = '2027-01-01T00:00:00Z'")
        machine = Live(root, self.release, self.folder, self.options)
        self.machine = machine
        self.boot_id()
        return machine

    def boot_id(self) -> None:
        self.boots += 1
        U.put(self.machine.root / "proc/sys/kernel/random/boot_id", "boot-%d\n" % self.boots)

    def apply_scenario(self) -> None:
        chosen = scenario(self.folder)
        machine = self.machine
        path = machine.root / "etc/cybertron/cybertron.env"
        lines = [line for line in path.read_text().splitlines() if not line.startswith("CYBERTRON_WEB_UPDATES=")]
        lines += ["CYBERTRON_WEB_UPDATES=on"] if chosen["policy"] == "on" else []
        if lines != path.read_text().splitlines():
            U.put(path, "\n".join(lines) + "\n")
        machine.free = 1 << 20 if chosen["upgrade"] == "fails" else 1 << 40
        machine.provision_error = {U.OLD: "after"} if chosen["upgrade"] == "goes-back-badly" else {}

        def during_provision():
            if chosen["upgrade"] == "breaks-off":
                raise U.Crash
            if chosen["upgrade"] == "old-updater-stays":        # the new version knows only another key
                staging = machine.root / "var/lib/cybertron-update/staging/tree"
                U.put(next(staging.glob("*/vm")) / "release-signers", self.other_key.line)

        machine.during_provision = during_provision

    def updater(self, action: str) -> None:
        """What the unit does."""
        mark = self.folder / "updater-at-work"
        mark.touch()
        try:
            getattr(self.machine.updater(), action)()
        except U.Crash:
            print("play_upgrade: the updater was killed")
        except Exception as exc:        # its own Stop, when there is nothing to do
            print("play_upgrade: %s: %s" % (type(exc).__name__, exc))
        finally:
            mark.unlink()

    def do(self, what: str) -> None:
        print("play_upgrade: %s" % what)
        if what == "restart":
            self.machine.command("restart", "cybertron.service")
        elif what == "boot":
            self.machine.end_server()
            self.boot_id()
            self.machine.boot()
        elif what == "recover":
            self.updater("recover")
        elif what == "quit":
            raise KeyboardInterrupt
        elif what == "reset":
            self.machine.end_server()
            self.new_machine()
            self.apply_scenario()
            self.machine.start("cybertron.service")

    def run(self) -> None:
        self.apply_scenario()
        self.machine.start("cybertron.service")
        while True:
            time.sleep(0.5)
            self.apply_scenario()
            with contextlib.suppress(FileNotFoundError):
                what = (self.folder / "do").read_text().strip()
                (self.folder / "do").unlink()
                self.do(what)
            if (self.machine.root / "var/lib/cybertron-update/request.json").exists():
                time.sleep(1)
                self.updater("upgrade")


def main() -> int:
    parser = argparse.ArgumentParser(description="A grid to try Settings > Updates in a browser.")
    parser.add_argument("--port", type=int, default=7718)
    parser.add_argument("--mock-port", type=int, default=8098)
    parser.add_argument("--auth", choices=("none", "password"), default="none")
    parser.add_argument("--folder", type=Path, help="must not exist yet; removed at the end")
    parser.add_argument("--serve", type=Path, help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.serve:
        return serve(options.folder, options.serve, options.port)

    if options.folder:
        options.folder.mkdir()
        folder = options.folder.resolve()
    else:
        folder = Path(tempfile.mkdtemp(prefix="cybertron-upgrade.")).resolve()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    mock = subprocess.Popen([sys.executable, str(REPO / "scripts/mock_llm.py"), "--port", str(options.mock_port)])
    playground = None
    try:
        playground = Playground(folder, options)
        print("\n  Open http://127.0.0.1:%d/ and go to Settings > Updates." % options.port)
        print("  Folder with the files scenario and do: %s" % folder)
        if options.auth == "password":
            print("  Setup token: %s" % U.TOKEN)
        print("  Ctrl-C ends it.\n", flush=True)
        playground.run()
    except KeyboardInterrupt:
        pass
    finally:
        if playground:
            playground.machine.end_server()
        mock.terminate()
        mock.wait()
        shutil.rmtree(folder, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
