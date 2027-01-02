"""Client for the root helper ``gridctl`` (SPEC section 2).

    await gridctl.run("program-create", slug, str(display)) -> dict
    await gridctl.run("program-env", slug, stdin="KEY=value\\n") -> dict
    await gridctl.run("program-localnet", slug, stdin="192.168.1.20:8080\\n") -> dict
    await gridctl.run("update-apply", "v1.2.3") -> dict

The real backend runs ``sudo -n /opt/cybertron/vm/gridctl <cmd> ...``. With ``CYBERTRON_FAKE=1``
an in-memory fake stands in so the server runs on a development machine.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Callable

log = logging.getLogger("cybertron.gridctl")

try:  # constants shared with the rest of the system
    from cybertron_common import paths as _paths

    _GRIDCTL_PATH = str(_paths.GRIDCTL)
    _SLUG_RE = _paths.SLUG_RE
except Exception:  # pragma: no cover - common package is always installed in production
    _GRIDCTL_PATH = "/opt/cybertron/vm/gridctl"
    _SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")

_ENV_LINE_RE = re.compile(r"^[A-Z_][A-Z0-9_]*=.*$")

# Arguments are slugs, integers and on/off; for an upgrade it is the tag of a release.
_ARG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_TAG_RE = re.compile(r"v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}")
_TAG_COMMANDS = frozenset({"update-wait", "update-apply"})
# These lock the store of their program themselves. They can take long and must not hold up the others.
_OWN_LOCK = frozenset({"snapshot-create", "snapshot-list", "snapshot-compare", "snapshot-restore", "snapshot-delete"})

# Read-only commands may run concurrently; everything else is serialized.
_READ_COMMANDS = frozenset({"program-status", "list", "update-policy", "storage-usage", "feature-lock", "secrets-status"})
# These two change something, but must not wait behind a program that is being created: turning the GPU off is one
# of them. gridctl puts them in order itself.
_UNQUEUED = frozenset({"gpu-link", "gpu-request"})
_TIMEOUTS = {"program-create": 300.0, "program-delete": 180.0, "program-status": 20.0, "list": 30.0, "update-policy": 20.0,
             "storage-usage": 150.0,      # it stops by itself after 120
             "feature-lock": 20.0, "gpu-link": 20.0, "gpu-request": 20.0,
             "snapshot-create": 600.0, "snapshot-compare": 300.0, "snapshot-restore": 2400.0}
_DEFAULT_TIMEOUT = 120.0

COMMANDS = frozenset({
    "program-create", "program-delete", "desktop-start", "desktop-stop", "desktop-restart", "program-status",
    "program-env", "program-sudo", "program-internet", "program-localnet", "firewall-sync", "list", "storage-usage",
    "update-policy", "update-wait", "update-cancel", "update-apply", "update-web", "feature-lock",
    "gpu-link", "gpu-request",
    "snapshot-create", "snapshot-list", "snapshot-compare", "snapshot-restore", "snapshot-delete",
    "secrets-status", "secrets-adopt", "secrets-settle", "secrets-forget",
})
# Of these the server uses only some forms: it may look at the locks, and has no way to set or remove one.
# It can cut the connection to the GPU and ask the host for something, but it cannot make the connection.
_ONLY_FORMS = {"feature-lock": frozenset({()}), "update-web": frozenset({("on",), ("off",)}),
               "gpu-link": frozenset({("off",), ("status",)}), "gpu-request": frozenset({("put",)})}
# gridctl refuses these itself while an upgrade runs; here they get a clearer answer (SPEC section 12).
NOT_DURING_UPDATE = frozenset({
    "program-create", "program-delete", "program-env", "program-sudo", "program-internet", "program-localnet",
    "snapshot-create", "snapshot-restore",
    "secrets-adopt", "secrets-settle", "secrets-forget"})
UPGRADE_RUNNING = "An upgrade is running. Try again when it has finished."


class GridctlError(RuntimeError):
    """gridctl exited non-zero, timed out or could not be started. ``status`` is for the HTTP answer."""

    status = 502


class GridctlBusy(GridctlError):
    """Refused for now, because an upgrade is running. Nothing was changed."""

    status = 409


def fake_mode() -> bool:
    return os.environ.get("CYBERTRON_FAKE", "").strip().lower() in ("1", "true", "yes", "on")


class _RealBackend:
    def __init__(self, path: str | None = None, use_sudo: bool = True):
        self.path = path or os.environ.get("CYBERTRON_GRIDCTL") or _GRIDCTL_PATH
        self.use_sudo = use_sudo

    async def run(self, cmd: str, args: tuple[str, ...], stdin: str | None) -> dict:
        argv = (["sudo", "-n"] if self.use_sudo else []) + [self.path, cmd, *args]
        timeout = _TIMEOUTS.get(cmd, _DEFAULT_TIMEOUT)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise GridctlError(f"could not run gridctl: {exc}") from exc
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(stdin.encode("utf-8") if stdin is not None else None), timeout
            )
        except asyncio.TimeoutError:
            _kill(proc)
            raise GridctlError(f"gridctl {cmd} timed out after {int(timeout)} s")
        except asyncio.CancelledError:
            _kill(proc)
            raise
        text = out.decode("utf-8", "replace").strip()
        data = _parse_json_object(text)
        if proc.returncode != 0:
            message = ""
            if isinstance(data, dict) and data.get("error"):
                message = str(data["error"])
            if not message:
                message = (err.decode("utf-8", "replace").strip() or text or "no output")[-500:]
            raise GridctlError(f"gridctl {cmd} failed: {message}")
        if not isinstance(data, dict):
            raise GridctlError(f"gridctl {cmd} returned unexpected output: {text[:200]!r}")
        if data.get("error"):
            raise GridctlError(f"gridctl {cmd} failed: {data['error']}")
        return data


def _kill(proc) -> None:
    # sudo runs as root, so the unprivileged server may not be allowed to signal it (EPERM);
    # gridctl then finishes on its own and its lock file keeps later commands in order.
    try:
        proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


def _parse_json_object(text: str):
    """gridctl prints one JSON object; tolerate stray lines printed before it."""
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


class FakeBackend:
    """In-memory gridctl. Desktops are 'active' as soon as they are created."""

    def __init__(self) -> None:
        self.programs: dict[str, dict] = {}
        self.calls: list[tuple] = []      # (cmd, *args) in order, for tests
        self.fail: dict[str, str] = {}    # cmd -> error message to raise, for tests
        self.firewall_syncs = 0
        self.web_updates = False          # as on a grid where nobody has switched it on
        self.locks = {"web-updates": False, "gpu": False, "sudo": False}
        self.gpu_on = False
        self.cut_gpu: Callable[[], None] = lambda: None     # the simulated computer, if there is one (gpu_fake.py)
        self.gpu_requests: list[str] = []       # lines left for the host, for tests and the simulation
        self.sudo_since_start: set[str] = set()     # as gridctl's marks: sudo was on since the desktop started
        self.disk: object | None = None   # the simulated programd, whose files the snapshots are of
        self.snapshots: dict[str, list[dict]] = {}      # slug -> newest first

    def _program(self, slug: str, create: bool = False) -> dict:
        program = self.programs.get(slug)
        if program is None:
            if not create:
                raise GridctlError(f"gridctl: unknown program {slug}")
            program = self.programs[slug] = {
                "display": 0, "desktop": "active", "programd": "active", "sudo": False,
                "internet": True, "env": "", "localnet": [],
            }
        return program

    def sudo_programs(self) -> list[str]:
        return sorted(slug for slug, b in self.programs.items()
                      if b["desktop"] == "active" and (b["sudo"] or slug in self.sudo_since_start))

    async def run(self, cmd: str, args: tuple[str, ...], stdin: str | None) -> dict:
        self.calls.append((cmd, *args))
        if cmd in self.fail:
            raise GridctlError(f"gridctl {cmd} failed: {self.fail[cmd]}")
        if cmd == "list":
            return {"programs": [
                {"slug": s, "display": b["display"], "desktop": b["desktop"], "programd": b["programd"],
                 "sudo": b["sudo"]}
                for s, b in sorted(self.programs.items())
            ]}
        if cmd == "storage-usage":      # made up, and the same each time
            return {"programs": {slug: {
                "home": 812_000_000 + 1_000_000 * len(slug), "browser": 423_000_000, "inbox": 38_000_000, "temp": 2_000_000,
                "more": False} for slug in sorted(self.programs)}}
        if cmd == "firewall-sync":
            self.firewall_syncs += 1
            return {"ok": True}
        if cmd == "secrets-status":     # where each env file is: run (memory), etc (an older version), none
            return {"ok": True, "env": {slug: "run" if program["env"] else "none" for slug, program in self.programs.items()}}
        if cmd in ("secrets-adopt", "secrets-settle", "secrets-forget"):      # the keys of a simulation are vault.FakeKeys
            return {"ok": True}
        if cmd == "update-policy":
            locked = self.locks["web-updates"]
            allowed = self.web_updates and not locked
            return {"allowed": allowed, "locked": locked, "can_switch": not locked, "reason": (
                "" if allowed else "upgrades from the web are locked on this computer" if locked else
                "upgrades from the web are switched off; switch them on in Settings > Updates, or run: "
                "sudo /opt/cybertron/vm/gridctl update-web on")}
        if cmd == "update-web":
            if self.locks["web-updates"] and args == ("on",):
                raise GridctlError("gridctl update-web failed: upgrades from the web are locked on this computer")
            self.web_updates = args == ("on",)
            return {"ok": True, "web_updates": args[0]}
        if cmd == "feature-lock":
            return {"ok": True, "locks": dict(self.locks)}
        if cmd == "gpu-link":
            if args == ("off",):
                self.gpu_on = False
                self.cut_gpu()
                return {"ok": True}
            return {"on": self.gpu_on, "sudo_programs": self.sudo_programs()}
        if cmd == "gpu-request":
            self.gpu_requests.append((stdin or "").strip())
            return {"ok": True}
        if cmd.startswith("update-"):
            raise GridctlError(f"gridctl {cmd} failed: this grid is a simulation and is not upgraded")
        if not args or not _SLUG_RE.match(args[0]):
            raise GridctlError(f"gridctl {cmd} failed: invalid slug")
        slug = args[0]
        if cmd == "program-create":
            if len(args) not in (2, 3) or not args[1].isdigit() or args[2:] not in ((), ("on",), ("off",)):
                raise GridctlError("gridctl program-create failed: invalid display number")
            program = self._program(slug, create=True)
            program.update(display=int(args[1]), desktop="active", programd="active")
            if len(args) == 3:
                program["internet"] = args[2] == "on"
            out = {"ok": True, "slug": slug, "display": program["display"]}
            if len(args) == 3:
                out["internet"] = args[2]
            return out
        if cmd.startswith("snapshot-"):
            return self._snapshot(cmd, slug, args[1:], stdin)
        if cmd == "program-delete":
            self.programs.pop(slug, None)
            self.snapshots.pop(slug, None)
            return {"ok": True}
        if cmd == "program-status":
            # A dev server restarted with an existing database has no memory of its programs;
            # treat them as up so the UI stays usable.
            program = self._program(slug, create=True)
            return {"desktop": program["desktop"], "programd": program["programd"], "display": program["display"]}
        program = self._program(slug, create=True)
        if cmd in ("desktop-start", "desktop-restart"):
            if self.gpu_on and program["sudo"]:
                raise GridctlError(f"gridctl {cmd} failed: Use GPU is on, and program '{slug}' has sudo")
            self.sudo_since_start.discard(slug)
            program.update(desktop="active", programd="active")
        elif cmd == "desktop-stop":
            self.sudo_since_start.discard(slug)
            program.update(desktop="inactive", programd="inactive")
        elif cmd == "program-env":
            text = stdin or ""
            for line in text.splitlines():
                if line and not _ENV_LINE_RE.match(line):
                    raise GridctlError("gridctl program-env failed: invalid env line")
            program["env"] = text
        elif cmd == "program-localnet":
            from cybertron_common import localnet

            try:
                program["localnet"] = localnet.clean_list(stdin or "")
            except localnet.LocalNetError as exc:
                raise GridctlError(f"gridctl program-localnet failed: {exc}")
            return {"ok": True, "slug": slug, "localnet": list(program["localnet"])}
        elif cmd in ("program-sudo", "program-internet"):
            if len(args) != 2 or args[1] not in ("on", "off"):
                raise GridctlError(f"gridctl {cmd} failed: expected on|off")
            if cmd == "program-sudo" and args[1] == "on" and self.locks["sudo"]:
                raise GridctlError("gridctl program-sudo failed: sudo is locked on this computer")
            if cmd == "program-sudo":
                if args[1] == "on" and self.gpu_on:
                    raise GridctlError("gridctl program-sudo failed: Use GPU is on")
                if args[1] == "on" or program["sudo"]:
                    self.sudo_since_start.add(slug)
            program["sudo" if cmd == "program-sudo" else "internet"] = args[1] == "on"
        return {"ok": True}


    def _snapshot(self, cmd: str, slug: str, args: tuple[str, ...], stdin: str | None) -> dict:
        kept = self.snapshots.setdefault(slug, [])
        public = [{k: v for k, v in s.items() if k not in ("tree", "dirs")} for s in kept]
        tree, dirs = self.disk._tree(slug) if self.disk is not None else ({}, set())
        if cmd == "snapshot-list":
            return {"snapshots": public, "bytes": sum(s["size"] for s in kept), "unfinished": None}

        def make(kind: str, why: str, run_id: int | None) -> dict:
            now = time.time()
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
            self._made += 1
            size = sum(len(data) for data, _ in tree.values())
            made = {"id": "%s-%04x" % (stamp, self._made % 65536), "kind": kind, "why": why, "run_id": run_id, "files": len(tree), "size": size,
                    "added": size, "left_out": 0, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
            kept.insert(0, {**made, "tree": dict(tree), "dirs": set(dirs)})
            return made
        if cmd == "snapshot-create":
            head = json.loads(stdin or "{}")
            if args[0] == "auto" and kept and {p: d for p, (d, _) in kept[0]["tree"].items()} == {p: d for p, (d, _) in tree.items()}:
                return {"ok": True, "id": kept[0]["id"], "unchanged": True}
            return {"ok": True, **make(args[0], str(head.get("why") or ""), head.get("run_id"))}
        found = next((s for s in kept if s["id"] == args[0]), None)
        if found is None:
            raise GridctlError("gridctl %s failed: this snapshot no longer exists" % cmd)
        if cmd == "snapshot-delete":
            kept.remove(found)
            return {"ok": True}
        then = found["tree"]
        home = "/home/program-%s/" % slug
        back, gone = sorted(set(then) - set(tree)), sorted(set(tree) - set(then))
        changed = sorted(p for p in set(then) & set(tree) if then[p][0] != tree[p][0])
        if cmd == "snapshot-compare":
            lists = {name: [p.removeprefix(home) for p in paths[:100]] for name, paths in
                     (("back_files", back), ("changed_files", changed), ("gone_files", gone))}
            return {"ok": True, "back": len(back), "changed": len(changed), "gone": len(gone), **lists}
        safety = make("safety", "Before going back to the snapshot of %s" % found["at"], None) if "without" not in args else {"id": None}
        tree.clear()
        tree.update(then)
        dirs.clear()
        dirs.update(found["dirs"])
        return {"ok": True, "id": found["id"], "safety": safety["id"], "written": len(back) + len(changed), "deleted": len(gone), "failed": 0}

    _made = 0


class Gridctl:
    def __init__(self, fake: bool | None = None, path: str | None = None):
        self.fake = fake_mode() if fake is None else bool(fake)
        self.backend = FakeBackend() if self.fake else _RealBackend(path)
        self.frozen: Callable[[], bool] = lambda: False     # replaced by api_update.Updates.frozen in create_app
        self._lock = asyncio.Lock()

    async def run(self, cmd: str, *args, stdin: str | None = None) -> dict:
        """Run one gridctl command and return its JSON object. Raises GridctlError."""
        if cmd not in COMMANDS:
            raise GridctlError(f"unknown gridctl command: {cmd}")
        str_args = tuple(str(a) for a in args)
        pattern = _TAG_RE if cmd in _TAG_COMMANDS else _ARG_RE
        for arg in str_args:
            if not pattern.fullmatch(arg):      # before sudo sees it
                raise GridctlError(f"invalid gridctl argument: {arg!r}")
        if cmd in _ONLY_FORMS and str_args not in _ONLY_FORMS[cmd]:
            raise GridctlError(f"invalid gridctl arguments for {cmd}")
        if cmd in _READ_COMMANDS or cmd in _UNQUEUED:
            return await self.backend.run(cmd, str_args, stdin)
        if cmd in _OWN_LOCK:
            if cmd in NOT_DURING_UPDATE and self.frozen():
                raise GridctlBusy(UPGRADE_RUNNING)
            return await self.backend.run(cmd, str_args, stdin)
        async with self._lock:
            if cmd in NOT_DURING_UPDATE and self.frozen():
                raise GridctlBusy(UPGRADE_RUNNING)
            log.info("gridctl %s %s", cmd, " ".join(str_args))
            return await self.backend.run(cmd, str_args, stdin)
