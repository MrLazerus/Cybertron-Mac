"""A machine for the tests of vm/cybertron-update: a grid in a temporary folder, and what surrounds the updater.

The updater itself runs for real, on real files and real databases below that folder. Only the edges are played:
systemd and the other commands, provision.sh, GitHub, the clock. ``Machine.provision`` does to the folder what
the real script does to a system, as far as a rollback has to undo it.
"""
from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from cybertron.db import Database
from release_support import Key, encode, manifest_for, pack, write_tree

REPO = Path(__file__).resolve().parent.parent
UPDATER = REPO / "vm" / "cybertron-update"
NOW = datetime(2027, 2, 1, 12, 0, 0, tzinfo=timezone.utc)
OLD, NEW = "0.2.0", "0.3.0"
TAG = "v" + NEW
TOKEN = "setup-" + "token-of-this-test"


@functools.cache
def compiled(path: Path):
    return compile(path.read_bytes(), str(path), "exec", dont_inherit=True)


def load_script(path: Path, name: str, **environment: str):
    """A program without .py as a module. DRY_RUN and the root are read when it is loaded."""
    module = types.ModuleType(name)
    module.__file__ = str(path)
    with mock.patch.dict(os.environ, {"DRY_RUN": "1", **environment}), \
            mock.patch.object(sys, "dont_write_bytecode", sys.dont_write_bytecode), \
            mock.patch.dict(sys.modules, {name: module}):
        exec(compiled(path), module.__dict__)
    return module


def load_updater(root: Path):
    return load_script(UPDATER, "cybertron_update_under_test", CYBERTRON_UPDATE_ROOT=str(root))


def put(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)                     # root could also write into a file without write permission
    path.write_text(text)
    os.chmod(path, mode)
    return path


def link(path: Path, target: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    os.symlink(target, path)


def code_tree(folder: Path, version: str, signers: str) -> Path:
    """A Cybertron folder with everything that the updater takes from one."""
    write_tree(folder, version=version, signers=signers)
    for name in ("vm/cybertron-update", "common/cybertron_common/release.py", "vm/systemd/cybertron-update.service",
                 "vm/systemd/cybertron-update-boot.service", "vm/systemd/cybertron-update-recover.service"):
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / name, target)
    put(folder / "vm/gridctl", "#!/usr/bin/python3\n# %s\n" % version, 0o755)
    return folder


class Release:
    """What GitHub offers: a signed release made of ``tree``."""

    def __init__(self, key: Key, tree: Path, version: str = NEW, **changes: object):
        self.tarball = pack(tree, "cybertron-mac-v" + version)
        self.manifest = manifest_for(self.tarball, version, **{"released_at": "2027-01-20T00:00:00Z", **changes})
        self.raw = encode(self.manifest)
        self.signatures = [key.sign(self.raw)]


UNIT_FILES = ("cybertron.service", "cybertron-firewall.service", "cybertron-firewall-check.service",
              "cybertron-firewall-check.timer", "cybertron-desktop@.service", "cybertron-programd@.service")
WANTS = {"multi-user.target.wants": ("cybertron.service", "cybertron-firewall.service"),
         "timers.target.wants": ("cybertron-firewall-check.timer",)}
REWRITTEN = {       # what every provision.sh writes again, each version in its own way
    "etc/sudoers.d/cybertron": 0o440, "etc/tmpfiles.d/cybertron.conf": 0o644, "etc/polkit-1/rules.d/49-cybertron.rules": 0o644,
    "etc/ssh/sshd_config.d/50-cybertron.conf": 0o644, "etc/apparmor.d/cybertron-chromium": 0o644,
    "etc/systemd/system/systemd-resolved.service.d/cybertron.conf": 0o644,
    **{"etc/systemd/system/" + name: 0o644 for name in UNIT_FILES},
}
SSH_RULE = "etc/ssh/sshd_config.d/50-cybertron.conf"
POLICIES = ("etc/opt/chrome/policies/managed/cybertron.json", "etc/chromium/policies/managed/cybertron.json")
ENV = ("# settings\nCYBERTRON_BIND=127.0.0.1\nCYBERTRON_PORT=7717\nCYBERTRON_DATA=/var/lib/cybertron\n"
       "CYBERTRON_AUTH=none\nCYBERTRON_WEB_UPDATES=on\n")


def build_grid(root: Path, key: Key) -> None:
    """Version 0.2.0 as it is installed, with a program, its data and the trust root."""
    opt = code_tree(root / "opt/cybertron", OLD, key.line)
    put(opt / "VERSION.json", json.dumps({"schema": 1, "version": OLD, "released_at": None}))
    for path, mode in REWRITTEN.items():
        put(root / path, "%s by %s\n" % (path, OLD), mode)
    for folder, names in WANTS.items():
        for name in names:
            link(root / "etc/systemd/system" / folder / name, "/etc/systemd/system/" + name)
    for path in POLICIES:
        put(root / path, '{"made by": "%s"}\n' % OLD)
    put(root / "etc/cybertron/.lock", "", 0o600)
    put(root / "etc/cybertron/layout", "2\n")
    put(root / "etc/cybertron/cybertron.env", ENV)
    put(root / "etc/cybertron/setup-token", TOKEN + "\n", 0o640)
    put(root / "etc/cybertron/browser", "/usr/bin/chromium\n")
    put(root / "usr/bin/chromium", "#!/bin/sh\n", 0o755)
    put(root / "usr/sbin/sshd", "#!/bin/sh\n", 0o755)
    (root / "run/sshd").mkdir(parents=True)     # somebody has logged in over ssh since the machine was started
    put(root / "etc/wsl.conf", "[boot]\nsystemd=true\n")
    put(root / "etc/os-release", 'ID=ubuntu\nVERSION_ID="24.04"\n')
    # of a single program, and of the trust root: never touched
    put(root / "etc/cybertron/programs/scout.conf", "DISPLAY_NUM=10\nINTERNET=on\n")
    put(root / "etc/sudoers.d/cybertron-program-scout", "program-scout\n", 0o440)
    link(root / "etc/systemd/system/multi-user.target.wants/cybertron-desktop@scout.service",
         "/etc/systemd/system/cybertron-desktop@.service")
    put(root / "etc/systemd/system/other.service", "not ours\n")
    (root / "var/lib/cybertron").mkdir(parents=True)
    (root / "var/lib/cybertron-update").mkdir(parents=True)
    trust = root / "usr/local/lib/cybertron-update"
    for name, source in (("cybertron-update", "vm/cybertron-update"), ("release.py", "common/cybertron_common/release.py"),
                         ("release-signers", "vm/release-signers"),
                         *[("units/" + unit, "vm/systemd/" + unit) for unit in
                           ("cybertron-update.service", "cybertron-update-boot.service", "cybertron-update-recover.service")]):
        target = trust / OLD / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(opt / source, target)
        if name.startswith("units/"):
            shutil.copyfile(opt / source, root / "etc/systemd/system" / name[6:])
    link(trust / "current", OLD)
    for folder in ("usr", "usr/local", "usr/local/lib"):
        os.chmod(root / folder, 0o755)
    database = Database(root / "var/lib/cybertron/grid.db")
    database.x("INSERT INTO programs(id, slug, name, display) VALUES(1, 'scout', 'Scout', 10)")
    database.x("INSERT INTO messages(program_id, role, content) VALUES(1, 'user', 'from before the upgrade')")
    database.set_setting("kill", "0")
    for name in ("one", "two"):
        database.x("INSERT INTO sessions(token_hash, created_at) VALUES(?, 'then')", (name,))
    database.close()


def rows(path: Path, sql: str) -> list:
    with contextlib.closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql).fetchall()


def picture(root: Path, *folders: str) -> dict:
    """Everything below these folders: path -> (type and mode, content)."""
    found = {}

    def look(name: str) -> None:            # without pathlib: some tests take thousands of these
        path = "%s/%s" % (root, name)
        kind = os.lstat(path).st_mode
        if stat.S_ISLNK(kind):
            found[name] = ("link", os.readlink(path))
        elif stat.S_ISDIR(kind):
            found[name] = (oct(stat.S_IMODE(kind)), None)
            for entry in sorted(os.listdir(path)):
                look("%s/%s" % (name, entry))
        else:
            with open(path, "rb") as handle:
                found[name] = (oct(stat.S_IMODE(kind)), handle.read())

    for folder in folders:
        if os.path.lexists(root / folder):
            look(folder)
    return found


class Crash(BaseException):
    """The process is gone: power loss, or killed."""


class Machine:
    """The edges of the updater. Attributes say how the parts behave; ``log`` has the commands."""

    def __init__(self, root: Path, release: Release | None = None):
        self.root = Path(root)
        self.module = load_updater(root)
        self.release = release
        self.log: list[str] = []
        self.clock = NOW
        self.ticks = 0.0
        self.starts = 0
        self.units = {"cybertron.service": "active", "cybertron-firewall.service": "active",
                      "cybertron-firewall-check.timer": "active", "cybertron-programd@scout.service": "active",
                      "cybertron-desktop@scout.service": "active", "ssh.service": "active"}
        self.invocation = {name: "%s-0" % name for name in self.units}
        self.tables = ["inet cybertron", "ip filter"]
        self.architecture = "amd64"
        self.free = 1 << 40
        self.devices: dict[str, int] = {}           # path -> number of its filesystem, default 1
        self.frees: dict[int, int] = {}
        self.inodes: int | None = 1 << 20
        self.broken: set[str] = set()               # versions whose server does not stay up
        self.failing: dict[str, int] = {}           # start of a command -> exit code
        self.provision_runs: list[tuple[str, list[str]]] = []
        self.provision_error: dict[str, str] = {}   # version -> "before", "after" the code is replaced, "hang"
        self.provision_output: dict[str, list[str]] = {}
        self.during_provision = lambda: None
        self.before_restart = lambda: None          # update_end in provision.sh
        self.server_starts: list[tuple[str, bool, bool]] = []       # (version, data of the new version, no data at all)
        self.helper_errors: dict[str, str | tuple[str, str]] = {}       # command -> text, or text and detail
        self.by_hand = False
        self.sshd_says = ""                         # why sshd refuses its configuration
        self.drops_ssh_rule = {OLD}                 # versions whose provision.sh then deletes its own rule
        self.real_self_check = True
        self.step = lambda: None                    # before everything that changes something; raises Crash in some tests
        self.gridctl = load_script(REPO / "vm/gridctl", "gridctl_of_the_machine", GRIDCTL_ROOT=str(root))

    def updater(self):
        return self.module.Updater(self)

    def request(self, tag: str = TAG) -> None:
        put(self.root / "var/lib/cybertron-update/request.json", json.dumps({"schema": 1, "tag": tag}), 0o600)

    def upgrade(self, tag: str = TAG) -> dict:
        self.request(tag)
        self.updater().upgrade()
        return self.status()

    def status(self) -> dict:
        return json.loads((self.root / "var/lib/cybertron-update/status.json").read_text())

    def marker(self) -> dict | None:
        path = self.root / "var/lib/cybertron-update/in-progress.json"
        return json.loads(path.read_text()) if path.exists() else None

    def version(self) -> str:
        return json.loads((self.root / "opt/cybertron/VERSION.json").read_text())["version"]

    def boot(self) -> None:
        """Power off and on again. systemd keeps to the order in the units. What is started is decided first: an
        empty unit file, which a power loss can leave, counts as masked then."""
        for name in self.units:
            self.units[name] = "inactive"           # ssh.service too: only the first connection starts it
        self.tables = ["ip filter"]
        shutil.rmtree(self.root / "run", True)      # in memory. ssh.service will make /run/sshd again
        desktops = (self.root / "etc/systemd/system/cybertron-desktop@.service").stat().st_size > 0
        marker = self.root / "var/lib/cybertron-update/in-progress.json"
        if marker.exists():
            with contextlib.suppress(self.module.Stop):     # main() ends with exit code 1 then
                self.updater().recover_boot()
        self.command("start", "cybertron-firewall.service")
        self.command("start", "cybertron.service")
        self.command("start", "cybertron-firewall-check.timer")
        if desktops:
            self.command("start", "cybertron-desktop@scout.service")
        if marker.exists():
            self.updater().recover()

    # --- what the updater calls ---

    def now(self) -> datetime:
        return self.clock + timedelta(seconds=int(self.ticks))

    def sleep(self, seconds: float) -> None:
        self.ticks += seconds

    def monotonic(self) -> float:
        return self.ticks

    def sync(self) -> None:
        self.log.append("sync")

    def space(self, path: str):
        device = self.devices.get(path, 1)
        return self.module.Space(device, self.frees.get(device, self.free), self.inodes)

    def run(self, command: list[str], seconds: float = 120) -> tuple[int, str]:
        text = " ".join(str(word).replace(str(self.root), "") for word in command)
        reading = text.startswith(("systemctl list-units", "nft list", "dpkg --print"))
        if not reading:
            self.step()
        self.log.append(text)
        for start, code in self.failing.items():
            if text.startswith(start):
                return code, "it failed"
        if command[0] == "systemctl":
            return self.command(*command[1:])
        if text == "nft list tables":
            return 0, "".join("table %s\n" % table for table in self.tables)
        if text.startswith("nft delete table"):
            self.tables.remove(" ".join(command[3:]))
        if text == "/usr/sbin/sshd -t":
            return self.sshd_test()
        if text == "dpkg --print-architecture":
            return 0, self.architecture + "\n"
        if text.endswith("/vm/gridctl update-policy"):
            return 0, json.dumps(self.gridctl.cmd_update_policy()) + "\n"
        if "--self-check" in command and self.real_self_check:
            done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                  env={**os.environ, "DRY_RUN": "1", "CYBERTRON_UPDATE_ROOT": str(self.root)})
            return done.returncode, done.stdout
        return 0, ""

    def must(self, *given, **options) -> str:
        return self.module.Machine.must(self, *given, **options)

    def sshd_test(self) -> tuple[int, str]:
        """``sshd -t``: it looks for its folder too, not only at the configuration."""
        if not (self.root / "run/sshd").is_dir():
            return 255, "Missing privilege separation directory: /run/sshd\n"
        return (255, self.sshd_says + "\n") if self.sshd_says else (0, "")

    def sshd_refuses(self, line) -> bool:
        """Block ssh_rule of provision.sh: it makes that folder, and ends when sshd still refuses."""
        if not os.access(self.root / "usr/sbin/sshd", os.X_OK):
            return False
        (self.root / "run/sshd").mkdir(parents=True, exist_ok=True)
        code, said = self.sshd_test()
        if code:
            line("sshd -t: " + said.strip())
            line("\x1b[1;31m[cybertron] ERROR:\x1b[0m the ssh server of this machine does not accept its configuration.")
        return bool(code)

    def command(self, verb: str, *names: str) -> tuple[int, str]:
        if verb == "list-units":
            return 0, "".join("%s loaded active running x\n" % name for name, state in self.units.items()
                              if name.startswith(names[-1].split("*")[0]) and state == "active")
        for name in names:
            if verb == "stop":
                self.units[name] = "inactive"
            elif verb in ("start", "restart", "try-restart") and not name.startswith("-"):
                for unit in [unit for unit in self.units if unit == name or "*" in name and unit.startswith(name.split("*")[0])]:
                    if verb == "start" and self.units[unit] == "active" or verb == "try-restart" and self.units[unit] != "active":
                        continue
                    self.start(unit)
        return 0, ""

    def start(self, unit: str) -> None:
        self.starts += 1
        self.units[unit] = "active"
        self.invocation[unit] = "%s-%d" % (unit, self.starts)
        if unit == "cybertron-firewall.service" and "inet cybertron" not in self.tables:
            self.tables.append("inet cybertron")
        if unit == "cybertron-desktop@scout.service":       # which wants the tool daemon
            self.command("start", "cybertron-programd@scout.service")
        if unit == "cybertron.service":
            self.units[unit] = self.start_server()

    def start_server(self) -> str:
        """The server opens its database, as the real one does, and the new version writes things into it."""
        with contextlib.suppress(FileNotFoundError):
            if self.status().get("database") == "restoring":
                return "activating"
        if not (self.root / "opt/cybertron").exists():
            return "activating"
        version = self.version()
        try:
            database = Database(self.root / "var/lib/cybertron/grid.db")
        except sqlite3.Error:
            return "activating"             # it ends at once, and systemd tries again and again
        try:
            self.server_starts.append((version, database.get_setting("new version") is not None,
                                       not database.q("SELECT * FROM programs")))
            if version != OLD:
                database.set_setting("new version", version)
                database.x("INSERT INTO messages(program_id, role, content) VALUES(1, 'user', 'written by the new version')")
        finally:
            database.close()
        return "failed" if version in self.broken else "active"

    def unit(self, name: str) -> dict:
        return {"ActiveState": self.units.get(name, "inactive"), "InvocationID": self.invocation.get(name, "")}

    def answer(self, host: str, port: int) -> int | None:
        self.log.append("GET %s %d" % (host, port))
        return 200 if self.units["cybertron.service"] == "active" and self.version() not in self.broken else None

    def manual_run(self) -> bool:
        return self.by_hand

    def database(self, arguments: list[str], beat) -> dict:
        self.step()
        self.log.append("database " + " ".join(arguments[:1]))
        if arguments[0] in self.helper_errors:
            error = self.helper_errors[arguments[0]]
            raise self.module.Stop(*([error] if isinstance(error, str) else error))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.module.helper_database(arguments)
        return json.loads(output.getvalue())

    def fetch_manifest(self, identity, beat) -> tuple[bytes, list[bytes]]:
        self.log.append("fetch manifest of %s" % identity.repo)
        return self.release.raw, list(self.release.signatures)

    def fetch_tarball(self, folder: Path, size: int, target: Path, beat) -> None:
        self.log.append("fetch tarball")
        target.write_bytes(self.release.tarball)

    def stream(self, command: list[str], seconds: float, line, beat) -> int:
        self.step()
        script, options = command[1], command[2:]
        self.provision_runs.append((script.replace(str(self.root), ""), options))
        return self.provision(Path(script).parent.parent, options, seconds, line)

    def provision(self, tree: Path, options: list[str], seconds: float, line) -> int:
        """What provision.sh does to the machine, in its order."""
        opt, etc = self.root / "opt/cybertron", self.root / "etc"
        version = self.module.release.describe_tree(self.module.release.folder_reader(tree)).version
        new = version != OLD
        for text in self.provision_output.get(version, []):
            line(text)
        if version not in self.drops_ssh_rule and self.sshd_refuses(line):      # before anything is changed, and again below
            return 1
        line("\x1b[1;36m[cybertron]\x1b[0m installing %s" % version)
        line("some output of apt")
        problem = self.provision_error.get(version)
        if new:
            put(etc / "cybertron/layout", "2\n")
            put(etc / "cybertron/cybertron.env", ENV + "CYBERTRON_NEW_SETTING=1\n")
            put(etc / "wsl.conf", "[boot]\nsystemd=true\n[interop]\nenabled=false\n")
            self.step()
            link(etc / "binfmt.d/WSLInterop.conf", "/dev/null")
            put(etc / "cybertron/allow-no-sandbox", "")
            put(etc / "cybertron/browser", "/usr/bin/chromium\n")
            with contextlib.suppress(FileNotFoundError):
                os.unlink(etc / "cybertron/setup-token")
            put(etc / "apparmor.d/cybertron-new-profile", "new\n")
            for path in POLICIES:
                put(self.root / path, '{"made by": "%s"}\n' % version)
        put(etc / "apparmor.d/cybertron-chromium", "etc/apparmor.d/cybertron-chromium by %s\n" % version)
        if problem == "before":
            line("\x1b[1;31m[cybertron] ERROR:\x1b[0m no network")
            return 1
        if problem == "hang":
            raise subprocess.TimeoutExpired("provision.sh", seconds)
        if new:
            self.during_provision()
        if tree != opt:
            staging, aside = opt.with_name("cybertron.new.77"), opt.with_name("cybertron.old.77")
            shutil.copytree(tree, staging)
            put(staging / "VERSION.json", json.dumps({"schema": 1, "version": version, "released_at": None}))
            os.rename(opt, aside)
            os.rename(staging, opt)
            shutil.rmtree(aside)
        if problem == "after":
            line("\x1b[1;31m[cybertron] ERROR:\x1b[0m the disk is full")
            return 1
        for path, mode in REWRITTEN.items():
            put(self.root / path, "%s by %s\n" % (path, version), mode)
        if version not in self.drops_ssh_rule:
            if self.sshd_refuses(line):
                return 1
        elif os.access(self.root / "usr/sbin/sshd", os.X_OK) and self.sshd_test()[0]:
            line("\x1b[1;33m[cybertron] WARNING:\x1b[0m sshd rejects its configuration with /%s; removing it" % SSH_RULE)
            os.unlink(self.root / SSH_RULE)
        if new:
            put(etc / "systemd/system/cybertron-extra.service", "new\n")
            link(etc / "systemd/system/multi-user.target.wants/cybertron-extra.service", "/etc/systemd/system/cybertron-extra.service")
            put(etc / "systemd/system/ssh.service.d/cybertron.conf", "new\n")
            self.units["cybertron-extra.service"] = "active"
            self.tables.append("ip6 cybertron_new")
        self.step()
        self.command("restart", "cybertron-firewall.service")
        self.before_restart()
        self.command("try-restart", "cybertron-programd@*.service")
        self.command("restart", "cybertron.service")
        self.command("start", "cybertron-firewall-check.timer")
        line("\x1b[1;33m[cybertron] WARNING:\x1b[0m a warning of %s" % version)
        line("  Setup token:  %s" % TOKEN)
        return 0


class Grid:
    """A grid that was built once, and copied for each test."""

    def __init__(self, folder: Path):
        self.folder = Path(folder).resolve()
        self.key = Key(self.folder)
        self.template = self.folder / "template"
        build_grid(self.template, self.key)
        self.tree = code_tree(self.folder / "tree", NEW, self.key.line)
        self.release = Release(self.key, self.tree)
        self.count = 0

    def machine(self, **attributes: object) -> Machine:
        self.count += 1
        root = self.folder / ("machine%d" % self.count)
        shutil.copytree(self.template, root, symlinks=True)
        machine = Machine(root, self.release)
        for name, value in attributes.items():
            assert hasattr(machine, name), name
            setattr(machine, name, value)
        return machine
