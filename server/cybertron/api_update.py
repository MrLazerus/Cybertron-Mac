"""Upgrades from the web, the server's part: Settings > Updates (SPEC 4.3 and section 12).

The server looks for a release, checks its signature and shows it. It installs nothing: that is done by
vm/cybertron-update as root, started through gridctl, which is told a release tag and nothing else, and
checks all of it again. What the updater does is read from two files in /var/lib/cybertron-update:
``status.json``, and ``in-progress.json``, of which only the existence counts here.

Two things follow from these files, and both end only with a final state, never after some time:

* **hold**: no new work starts, from the moment somebody asks for the upgrade (``Runtime.held``);
* **freeze**: nothing is changed, from the moment the database is copied (``auth.auth_middleware``,
  ``Gridctl.run``). A rollback puts that copy back, so a change made later could be lost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

from aiohttp import web

from cybertron_common import paths, release

from . import __version__, hostinfo
from .api_util import ApiError, as_bool, get_ctx, json_response, maintenance, read_json, refuse_while_frozen
from .gridctl import UPGRADE_RUNNING, GridctlError
from .storage import STILL_TIDYING

log = logging.getLogger("cybertron.update")

EARLY = ("preflight", "downloading", "verifying")       # nothing has been copied yet
LATE = ("backing_up", "installing", "checking", "committing", "rolling_back", "recovering")
FINAL = ("done", "failed", "rolled_back", "rollback_failed")
NOT_STARTED = ("waiting", "cancelled")                  # written by gridctl, not by the updater

CHECK_PAUSE = 10.0              # seconds between two checks for a release
RESUME_DELAY = 60.0             # a wait that outlived a restart of the server starts nothing earlier than this
START_SECONDS = 60.0            # the updater shows a sign of life within this time
SILENT_SECONDS = 600.0          # without a heartbeat for this long, and without a unit at work: interrupted
PREPARE_LEFT = timedelta(minutes=10)    # with less of a wait left than this, empty space is not given back first
LOOK_SECONDS, IDLE_SECONDS = 2.0, 10.0      # between two looks at the files
CANCEL_PAUSE = 60.0             # before a cancellation that failed is tried again
POLICY_SECONDS = 5.0            # what root allows is asked for at most this often, however many pages are open
SYSTEMCTL_SECONDS = 20.0

UNITS = ("cybertron-update.service", "cybertron-update-boot.service", "cybertron-update-recover.service")
RECOVER_COMMAND = "sudo systemctl start cybertron-update-recover.service"
LOG_COMMAND = "sudo journalctl --no-pager -n 50 -u cybertron-update"
SWITCHED_OFF = "Upgrades from this page are switched off."
LOCKED = "Upgrades from this page are locked on this computer. The person who looks after it can unlock them."

UPGRADE_WAITING = "An upgrade is about to start, so no new work starts. It can be cancelled in Settings > Updates."
NOT_OFFERED = "This is not the release that was checked last. Check for updates again."

_TAG_RE = re.compile(r"v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}")
_UPDATER_RE = re.compile(r"([0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4})(?:\+[0-9]{1,6})?")

# What a look for a release can end with, besides "available". These are answers, not errors: the release was
# checked, or there is none to check. A code that is in neither list means that GitHub could not be asked.
ANSWERS = {"current": "current", "older": "older", "expired": "expired", "replay": "replay", "future": "future",
           "none": "none", "no_key": "no_key", "manual": "manual", "layout": "manual", "min_from": "manual",
           "min_updater": "manual"}
NOT_GENUINE = ("signature", "unknown_key", "manifest", "schema", "version", "repo", "edition", "tag", "signers")

# The launcher on the computer that hosts the grid: an upgrade from the web does not touch it.
LAUNCHERS = {
    "lima": ("mac", "bash mac/cybertron upgrade --fast"),
    "wsl": ("windows", r"powershell -ExecutionPolicy Bypass -File .\windows\Install-Cybertron.ps1"),
}


class Found(NamedTuple):
    """What the files say."""
    status: dict            # status.json
    state: str              # "" = there never was an upgrade
    active: bool            # the updater is at work, or was interrupted
    frozen: bool


class Wait(NamedTuple):
    """An upgrade that waits until no program works."""
    tag: str
    requested_at: str
    not_before: float       # monotonic
    resumed: bool           # it was there when this server started


def _read_object(path: Path) -> dict | None:
    """A JSON object; None when there is no file, {} when it cannot be used."""
    try:
        data = json.loads(Path(path).read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _time(text: object) -> datetime | None:
    try:
        return release.parse_time(text)         # type: ignore[arg-type]
    except release.ReleaseError:
        return None


def _older(version: object, than: object) -> bool | None:
    """None when one of them is not a version."""
    try:
        return release.parse_version(version) < release.parse_version(than)     # type: ignore[arg-type]
    except release.ReleaseError:
        return None


def _sentence(text: str) -> str:
    text = text.strip()
    text = text[:1].upper() + text[1:]
    return text if not text or text[-1] in ".!?" else text + "."


def _reason(exc: GridctlError) -> str:
    """The text of a gridctl error for somebody who never heard of gridctl."""
    return _sentence(re.sub(r"^gridctl [a-z-]+ failed: ", "", str(exc)))


async def _units_active() -> bool:
    """Whether one of the updater's units is at work, or may be: systemd can be slow on a busy machine, and that
    does not mean that nobody works. Reading it needs no rights."""
    try:
        process = await asyncio.create_subprocess_exec(
            "systemctl", "show", "-p", "ActiveState", "--value", *UNITS, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return False
    try:
        out, _ = await asyncio.wait_for(process.communicate(), SYSTEMCTL_SECONDS)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return True
    return any(word not in ("inactive", "failed") for word in out.decode("ascii", "replace").split())


def _no_download(identity: release.Identity, signers: tuple) -> release.Release:
    raise release.ReleaseError("network", "This grid is a simulation and does not contact GitHub.")


class Updates:
    """``ctx.updates``. The attributes that say where things are and how they are asked are replaced in tests."""

    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.folder = Path(paths.UPDATE_DIR)
        self.version_file = Path(paths.VERSION_FILE)
        self.identity_file = Path(paths.INSTALL_DIR) / release.IDENTITY_FILE
        self.signers_file = Path(paths.RELEASE_SIGNERS_FILE)
        self.layout_file = Path(paths.ETC_DIR) / "layout"
        self.proc = Path("/proc")
        self.fetch = _no_download if ctx.fake else release.fetch_latest
        self.units_active = _units_active
        self.platform = hostinfo.detect_platform
        self.monotonic = time.monotonic

        self._lock = asyncio.Lock()             # one change at a time: apply, cancel, and what tick() decides
        self._wait: Wait | None = None
        self._asking = False                    # apply() is between its first look at the programs and its end
        self._started: tuple[float, str, tuple] | None = None   # (until, tag, result before) after update-apply
        # Giving empty space back before the backup (storage.py): "" | "due" | "running". One attempt for each
        # wait, and only for one that was asked for on the page of this server.
        self._preparing = ""
        self._dropped: dict[tuple, float] = {}  # waits that go no further -> when to try to cancel them again
        # After an upgrade that never began: what is shown instead of the file, and the result that is in the file.
        self._not_started: tuple[dict, tuple] | None = None
        self._interrupted = False
        self._held = False                      # somebody was told to wait, so _let_go() has something to do
        self._policy: tuple[float, dict] | None = None          # (until, answer)
        self._policy_lock = asyncio.Lock()
        self.last_check: dict | None = None     # both only in memory: after a restart one checks again
        self._offer: release.Manifest | None = None
        self._checking = False
        self._next_check = 0.0
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    # -- what the files say ----------------------------------------------------------------------
    def look(self) -> Found:
        """The updater writes its marker before the status shows that something is going on, and removes it after
        the status shows the end. An active state without a marker is a leftover, and nothing waits for it."""
        marker = self.folder / "in-progress.json"
        active = os.path.lexists(marker)
        status = _read_object(self.folder / "status.json")
        state = (status or {}).get("state")
        if not isinstance(state, str):
            state = "" if status is None else "unknown"
        if not active and state not in FINAL + NOT_STARTED + ("",):
            active = os.path.lexists(marker)        # it began between the two looks
            if not active:
                again = _read_object(self.folder / "status.json") or {}
                if again.get("state") in FINAL:     # or it ended
                    return Found(again, again["state"], False, False)
                return Found(status or {}, "left", False, False)
        if not active or state in FINAL:
            return Found(status or {}, state, False, False)
        if state in NOT_STARTED:                    # the marker is there, and the status comes next
            return Found(status or {}, "preflight", True, False)
        if state in EARLY:
            return Found(status or {}, state, True, False)
        return Found(status or {}, state or "unknown", True, True)

    def frozen(self) -> bool:
        return self.look().frozen

    def active(self) -> bool:
        """The updater was started, or is at work. Not while an upgrade only waits."""
        return self._started is not None or self.look().active

    def poke(self) -> None:
        """Look again now: what an upgrade may be waiting for has ended."""
        self._wake.set()

    @property
    def _storage(self) -> Any:
        return getattr(self.ctx, "storage", None)       # None in tests that have no need for it

    def _tidying(self) -> bool:
        """The write-ahead file of the database is as large as the database. A rollback would read all of it."""
        return self._storage is not None and self._storage.owed()

    def hold(self) -> str:
        """Why no new work may start; "" when it may."""
        found = self.look()
        if self._started is not None or found.active:
            reason = UPGRADE_RUNNING
        else:
            reason = UPGRADE_WAITING if self._asking or self._waits(found) else ""
        if reason:
            self._held = True
        return reason

    def _waits(self, found: Found) -> bool:
        """An upgrade waits, and goes on: also one that was asked for on the command line a moment ago, which
        tick() has not seen yet."""
        return found.state == "waiting" and self._wait_key(found.status) not in self._dropped

    # -- what is installed -----------------------------------------------------------------------
    def recorded_version(self) -> str | None:
        version = (_read_object(self.version_file) or {}).get("version")
        return version if isinstance(version, str) else None

    def version(self) -> str:
        return self.recorded_version() or __version__

    def installed(self) -> dict:
        record = _read_object(self.version_file) or {}
        launcher = record.get("launcher")
        if not isinstance(launcher, dict) or not all(isinstance(launcher.get(k), str) for k in ("kind", "version")):
            launcher = None
        return {"version": self.version(), "platform": self.platform(), "launcher": launcher, **{
            name: record[name] if isinstance(record.get(name), str) else None
            for name in ("commit", "source", "installed_at", "released_at")}}

    def launcher_note(self, installed: dict) -> dict | None:
        """Shown when the launcher on the Mac or PC is older than the newest release wants, or not known."""
        kind, command = LAUNCHERS.get(installed["platform"], ("", ""))
        if not kind:
            return None
        launcher = installed["launcher"]
        version = launcher["version"] if launcher and launcher["kind"] == kind else None
        seen = self._seen_record() or {}
        wanted = (seen.get("launcher_min") or {}).get(kind)
        if version is not None and not _older(version, wanted):
            return None
        return {"kind": kind, "version": version, "wanted": wanted, "command": command}

    async def policy(self) -> dict:
        """For the page. apply() asks root itself."""
        async with self._policy_lock:
            if self._policy is not None and self.monotonic() < self._policy[0]:
                return self._policy[1]
            return await self._ask_policy()

    async def _ask_policy(self) -> dict:
        answer = await self._read_policy()
        self._policy = (self.monotonic() + POLICY_SECONDS, answer)
        return answer

    async def _read_policy(self) -> dict:
        try:
            reply = await self.ctx.gridctl.run("update-policy")
        except GridctlError as exc:
            return {"allowed": False, "reason": "The settings of this grid could not be read. " + _reason(exc),
                    "locked": False, "can_switch": False}
        allowed, locked = reply.get("allowed") is True, reply.get("locked") is True
        can_switch = reply.get("can_switch") is True and not locked
        self._note_policy("on" if allowed else "off", locked)
        reason = "" if allowed else LOCKED if locked else SWITCHED_OFF if can_switch else _sentence(
            str(reply.get("reason") or "upgrades from the web are not allowed on this grid"))
        return {"allowed": allowed, "reason": reason, "locked": locked, "can_switch": can_switch}

    def _note_policy(self, switch: str, locked: bool, own: bool = False) -> None:
        """gridctl cannot write the audit log of the server. So a change that somebody made on the command line
        gets its entry when the server sees it. ``own``: this server has just made it, and logged it."""
        if self.frozen() or (maintenance(self.ctx) and not own):
            return                              # the database may be put back, or is copied; the next look sees it again
        now = {"switch": switch, "locked": locked}
        try:
            before = json.loads(self.ctx.db.get_setting("update_web_seen") or "null")
        except ValueError:
            before = None
        if before == now:
            return
        self.ctx.db.set_setting("update_web_seen", json.dumps(now))
        if own or not isinstance(before, dict):
            return
        if before.get("locked") != locked:      # under a lock the switch says nothing about itself
            self.ctx.audit.log("system", "update.lock_seen", {"value": "on" if locked else "off"})
        elif not locked:
            self.ctx.audit.log("system", "update.web_seen", {"value": switch})

    async def switch_web(self, on: bool) -> dict:
        """The switch "Upgrades from this page"."""
        async with self._policy_lock:
            policy = await self._read_policy()
            if on and policy["locked"]:
                raise ApiError(403, LOCKED)
            if on and not policy["can_switch"]:
                raise ApiError(409, policy["reason"] or "Upgrades from this page cannot be switched on here.")
            try:
                await self.ctx.gridctl.run("update-web", "on" if on else "off")
            except GridctlError as exc:
                raise ApiError(exc.status, "Upgrades from this page could not be switched %s. %s"
                               % ("on" if on else "off", _reason(exc)))
            self.ctx.audit.log("user", "update.web_on" if on else "update.web_off", "")
            self._note_policy("on" if on else "off", policy["locked"], own=True)
            return await self._ask_policy()

    # -- looking for a release -------------------------------------------------------------------
    def _seen_record(self) -> dict | None:
        try:
            data = json.loads(self.ctx.db.get_setting("update_seen") or "null")
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _seen(self) -> release.Seen | None:
        record = self._seen_record() or {}
        released_at = _time(record.get("released_at"))
        if released_at is None or _older(record.get("version"), "0.0.0") is None:
            return None
        return release.Seen(record["version"], released_at)

    def _remember(self, manifest: release.Manifest) -> None:
        seen = self._seen()
        if seen is not None and _older(manifest.version, seen.version):
            return
        latest = max(manifest.released_at, seen.released_at) if seen else manifest.released_at
        self.ctx.db.set_setting("update_seen", json.dumps({
            "version": manifest.version, "released_at": release.format_time(latest),
            "launcher_min": manifest.launcher_min}))

    def _ask(self) -> release.Release:
        """In a worker thread: the manifest and its signatures, nothing else. Without a key nobody is asked."""
        try:
            identity = release.parse_identity(self.identity_file.read_bytes())
        except (OSError, release.ReleaseError) as exc:
            raise release.ReleaseError("signers", "This installation does not say where its releases come from. Upgrade by "
                                                  "hand.", getattr(exc, "detail", "") or release.technical(exc)) from None
        try:
            signers = release.parse_signers(self.signers_file.read_bytes())
        except FileNotFoundError:
            signers = ()
        except OSError as exc:
            raise release.ReleaseError("signers", "The file with the release keys of this grid cannot be read.",
                                       release.technical(exc)) from None
        if not signers:
            raise release.ReleaseError("no_key", "No release key is installed on this grid, so releases cannot be "
                                                 "checked. Upgrade by hand once from an up-to-date folder.")
        return self.fetch(identity, signers)

    def _updater(self) -> tuple[str, int]:
        """(version of the installed updater, layout of this installation), as root will see them."""
        try:
            match = _UPDATER_RE.fullmatch(os.readlink(self.signers_file.parent))
        except OSError:
            match = None
        try:
            layout = int(self.layout_file.read_text("ascii").split("\n")[0].strip())
        except (OSError, ValueError):
            layout = 0
        return (match.group(1) if match else "0.0.0"), layout

    def _judge(self, manifest: release.Manifest, installed: dict) -> None:
        """Raises a ReleaseError with one of the codes in ANSWERS when this release is not offered."""
        release.check_fresh(manifest, clock=self.now(), installed_released_at=_time(installed["released_at"]),
                            seen=self._seen())
        self._remember(manifest)
        updater, layout = self._updater()
        release.check_upgrade(manifest, installed=installed["version"], updater=updater, layout=layout)

    async def check(self) -> dict:
        if self._checking:
            raise ApiError(409, "A check is already running.")
        if self.hold():
            raise ApiError(409, "An upgrade is already under way.")
        wait = self._next_check - self.monotonic()
        if wait > 0:
            seconds = math.ceil(wait)
            raise ApiError(429, "Updates were checked a moment ago. Try again in %d second%s."
                           % (seconds, "" if seconds == 1 else "s"), {"Retry-After": str(seconds)})
        self._checking = True
        self._offer = None                      # whatever comes out, the release from before does not count any more
        manifest, outcome, message, status = None, "available", "", 200
        try:
            installed = self.installed()
            manifest = (await asyncio.to_thread(self._ask)).manifest
            self._judge(manifest, installed)
            message = "Cybertron %s is available." % manifest.version
            self._offer = manifest
        except release.ReleaseError as exc:
            message, outcome = str(exc), ANSWERS.get(exc.code, "error")
            if outcome == "error":
                message, detail = _sentence(message), exc.detail
                if exc.code in ("manifest", "version"):     # these say what is wrong with it, in the words of its author
                    message, detail = "The description of the newest release cannot be used.", exc.in_full()
                # Only here: the page and the audit log are read by people to whom an exception says nothing.
                log.warning("the check for a release did not work (%s): %s%s", exc.code, message,
                            " [%s]" % detail if detail else "")
                manifest = None
                status = 409 if exc.code in NOT_GENUINE else 502
        except BaseException:
            self.last_check = None
            raise
        finally:
            self._checking = False
            self._next_check = self.monotonic() + CHECK_PAUSE
        self.last_check = {"at": release.format_time(self.now()), "outcome": outcome, "message": message}
        if manifest is not None:
            self.last_check.update(
                tag=manifest.tag, version=manifest.version, notes=manifest.notes,
                released_at=release.format_time(manifest.released_at), expires_at=release.format_time(manifest.expires_at))
        self.ctx.audit.log("user", "update.check", {"outcome": outcome, **({"tag": manifest.tag} if manifest else {
            "error": message} if outcome == "error" else {})})
        if status != 200:
            raise ApiError(status, message)
        return self.last_check

    # -- asking for the upgrade ------------------------------------------------------------------
    def _refuse_while_busy(self) -> None:
        found = self.look()
        self._notice(found)
        if self._waits(found) and self._started is None:
            raise ApiError(409, "An upgrade is already waiting.")
        if self._started is not None or found.active:
            raise ApiError(409, "An upgrade is already running.")

    async def apply(self, tag: str, running: str) -> None:
        async with self._lock:
            self._refuse_while_busy()
            policy = await self._ask_policy()
            if not policy["allowed"]:
                raise ApiError(403, policy["reason"])
            self._refuse_while_busy()           # the answer took a moment, and root may have asked for one meanwhile
            if self._offer is None or self._offer.tag != tag:
                raise ApiError(409, NOT_OFFERED)
            if self._tidying():
                raise ApiError(409, STILL_TIDYING)
            # From here on no work starts, so what is counted now cannot grow.
            self._asking = self._held = True
            if self._storage is not None:
                self._storage.upgrade_begins()
            before = self._result_key(self.look())
            try:
                programs = self.ctx.runtime.busy_programs()
                if programs and running == "refuse":
                    raise ApiError(409, "Programs are working: %s. Choose whether to wait for them or to stop them."
                                   % ", ".join(program["name"] for program in programs))
                # Written first: a rollback puts back the database as it was before the upgrade.
                self.ctx.audit.log("user", "update.apply", {
                    "tag": tag, "from_version": self.version(),
                    **({"running": running, "programs": [program["name"] for program in programs]} if programs else {})})
                await self._clear_old_wait()
                if programs and running == "stop":
                    await asyncio.gather(*(self.ctx.runtime.stop(program["id"]) for program in programs),
                                         return_exceptions=True)
                    programs = self.ctx.runtime.busy_programs()     # those that take longer are waited for
                self._not_started = None
                prepare = self._storage is not None and self._storage.due_before_upgrade()
                if programs or prepare:
                    await self.ctx.gridctl.run("update-wait", tag)
                    if not self._adopt(self.look()):
                        raise GridctlError("There is no record of the waiting upgrade")
                    self._preparing = "due" if prepare else ""
                else:
                    await self._start(tag)
            except GridctlError as exc:
                message = "The upgrade could not be started. " + _reason(exc)
                self._note_not_started(tag, message, before)
                raise ApiError(409 if self.look().active else 502, message)
            finally:
                self._asking = False
                self._let_go()
        self._wake.set()

    async def _clear_old_wait(self) -> None:
        """A wait that goes no further, but could not be cancelled until now, would be in the way."""
        if self.look().state == "waiting":
            await self.ctx.gridctl.run("update-cancel")

    async def _start(self, tag: str) -> None:
        self._started = (self.monotonic() + START_SECONDS, tag, self._result_key(self.look()))
        try:
            await self.ctx.gridctl.run("update-apply", tag)
        except BaseException:
            self._started = None
            raise

    async def cancel(self) -> None:
        async with self._lock:
            found = self.look()
            if self._started is not None or found.active:
                raise ApiError(409, "The upgrade has already started and cannot be cancelled.")
            self._notice(found)
            if not self._waits(found):
                raise ApiError(409, "No upgrade is waiting.")
            self.ctx.audit.log("user", "update.cancel", {"tag": self._wait_key(found.status)[0]})
            try:
                await self.ctx.gridctl.run("update-cancel")
            except GridctlError as exc:
                raise ApiError(409 if self.look().active else 502, "The upgrade could not be cancelled. " + _reason(exc))
            self._wait = None
            self._end_preparing()
            self._let_go()

    def _end_preparing(self) -> None:
        if self._preparing == "running":
            self._storage.upgrade_begins()
        self._preparing = ""

    def _let_go(self) -> None:
        """When the hold is over: start what was queued in the meantime. Only a new message and un-pausing a
        program do that otherwise."""
        if self._held and not self.hold():
            self._held = False
            self.ctx.runtime.start_queued()

    # -- the wait, and its end -------------------------------------------------------------------
    def boot_mark(self) -> str:
        """As in gridctl: a WSL distribution that is started again can keep the kernel, and with it the boot id,
        so the start time of process 1 counts too."""
        try:
            boot = (self.proc / "sys/kernel/random/boot_id").read_text("ascii").strip()
            started = (self.proc / "1/stat").read_text("utf-8", "replace").rpartition(")")[2].split()[19]
        except (OSError, ValueError, IndexError):
            return "unknown"
        return "%s:%s" % (boot, started)

    @staticmethod
    def _wait_key(status: dict) -> tuple[str, str]:
        return str(status.get("tag")), str(status.get("requested_at"))

    def _why_not(self, status: dict, own: bool) -> str:
        """Why a wait in the file goes no further; "" when it does. ``own``: this server has asked for it or
        taken it over, so the machine cannot have been restarted since."""
        deadline = _time(status.get("deadline"))
        if deadline is None or _time(status.get("requested_at")) is None or not _TAG_RE.fullmatch(str(status.get("tag"))):
            return "Its record is damaged."
        if deadline <= self.now():
            own_work = (self._preparing or self._tidying()) and not self.ctx.runtime.busy_programs()
            return "Cybertron did not get ready in time." if own_work else "The programs did not finish in time."
        mark = "" if own else self.boot_mark()
        if not own and (status.get("boot") != mark or mark == "unknown"):
            return "The machine was restarted in the meantime."
        if status.get("from_version") != self.recorded_version():
            return "Another version of Cybertron was installed in the meantime."
        return ""

    def _adopt(self, found: Found, own: bool = True, resumed: bool = False) -> bool:
        """Take over the wait in the file. False when there is none that can go on."""
        if found.state != "waiting" or self._why_not(found.status, own):
            return False
        tag, requested_at = self._wait_key(found.status)
        self._wait = Wait(tag, requested_at, self.monotonic() + (RESUME_DELAY if resumed else 0), resumed)
        self._preparing = ""
        return True

    def start(self) -> None:
        """Before the runtime starts: after a restart in the middle of an upgrade no work may begin."""
        self._notice(self.look(), resumed=True)
        self.hold()
        self._task = asyncio.get_running_loop().create_task(self._watch(), name="cybertron-updates")

    def _notice(self, found: Found, resumed: bool = False) -> None:
        """Take over or drop a wait that this server has not asked for: it was there when the server started
        (``resumed``), or somebody asked for it on the command line."""
        if self._started is not None or not self._waits(found):
            return
        key = self._wait_key(found.status)
        if self._wait is not None and self._wait[:2] == key:
            return
        if self._drop_reason(found.status):     # cancelled before a restart of this server; gridctl was not told yet
            self._dropped[key] = 0.0
            return
        if not self._adopt(found, own=False, resumed=resumed):
            self._drop(found.status, self._why_not(found.status, own=False))
        elif resumed:
            self.ctx.audit.log("system", "update.wait_resumed", {name: found.status[name] for name in ("tag", "deadline")})
        else:
            self.ctx.audit.log("system", "update.apply", {
                "tag": found.status["tag"], "from_version": self.version(), "running": "wait"})

    def _drop(self, status: dict, reason: str) -> None:
        """This wait goes no further. tick() tells gridctl; the grid does not wait for that."""
        key = self._wait_key(status)
        if key not in self._dropped:
            self._dropped[key] = 0.0
            self.ctx.db.set_setting("update_wait_end", json.dumps({"wait": key, "reason": reason}))
            self.ctx.audit.log("system", "update.wait_cancelled", {"tag": key[0], "reason": reason})
        self._wait = None
        self._end_preparing()

    def _drop_reason(self, status: dict) -> str:
        try:
            record = json.loads(self.ctx.db.get_setting("update_wait_end") or "{}")
            return str(record["reason"]) if record.get("wait") == list(self._wait_key(status)) else ""
        except (ValueError, KeyError, AttributeError):
            return ""

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _watch(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("looking after the upgrade failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), LOOK_SECONDS if self._held or self._dropped else IDLE_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> None:
        """Look at the files and do what is due."""
        async with self._lock:
            found = self.look()
            if found.state == "waiting":
                await self._look_at_wait(found)
            else:
                self._wait = None                   # somebody ended it, or it started, without this server
                self._end_preparing()
                self._dropped.clear()
            if self._started is not None:
                await self._look_at_start(found)
            found = self.look()
            self._never_began(found)
            self._interrupted = found.active and self._silent(found.status) and not await self.units_active()
            self.hold()
            self._let_go()
            if not maintenance(self.ctx):
                self._note_result(found)            # last: it writes, and what comes before must not depend on that

    async def _look_at_wait(self, found: Found) -> None:
        key = self._wait_key(found.status)
        if self._started is not None:
            return
        self._notice(found)
        if key in self._dropped:
            if self.monotonic() >= self._dropped[key]:
                self._dropped[key] = self.monotonic() + CANCEL_PAUSE
                try:
                    await self.ctx.gridctl.run("update-cancel")
                    del self._dropped[key]
                except GridctlError as exc:
                    log.warning("the upgrade that was waiting could not be cancelled: %s", exc)
            return
        assert self._wait is not None
        reason = self._why_not(found.status, own=True)
        if reason:
            self._drop(found.status, reason)
        elif self.monotonic() >= self._wait.not_before and not self.ctx.runtime.busy_programs():
            if self._prepare(found.status) or self._tidying():
                return                              # storage.py calls poke() when that has ended
            try:
                await self._start(self._wait.tag)
            except GridctlError as exc:
                self._drop(found.status, _reason(exc))
            self._wait = None

    def _prepare(self, status: dict) -> bool:
        """Is empty space being given back, so that the backup gets smaller? However that ends, the upgrade goes on."""
        if self._preparing == "due":
            deadline = _time(status.get("deadline"))
            enough = deadline is not None and deadline - self.now() >= PREPARE_LEFT
            self._preparing = "running" if enough and self._storage.begin_before_upgrade() else ""
        elif self._preparing == "running" and not (self._storage.job is not None and self._storage.job.before_upgrade):
            self._preparing = ""
        return self._preparing == "running"

    async def _look_at_start(self, found: Found) -> None:
        """Between update-apply and the first sign of the updater."""
        assert self._started is not None
        until, tag, before = self._started
        if found.active or (found.state in FINAL and self._result_key(found) != before):
            self._started = None
        elif self.monotonic() >= until and not await self.units_active():
            self._started = None
            message = "The upgrade did not start: the updater gave no sign of life."
            self._note_not_started(tag, message, before, LOG_COMMAND)
            if found.state == "waiting":
                self._drop(found.status, message)

    def _note_not_started(self, tag: str, message: str, before: tuple, command: str = "") -> None:
        """The updater has written nothing about this upgrade, and the browser may have stopped waiting for the
        answer, so the page learns it from here. ``before``: the result in the file when it was asked for."""
        self._not_started = ({"state": "failed", "tag": tag, "from_version": self.version(), "message": message,
                              "finished_at": release.format_time(self.now()), "command": command}, before)
        self.ctx.audit.log("system", "update.result", {"tag": tag, "state": "failed", "message": message})

    def _never_began(self, found: Found) -> dict | None:
        """What to show for an upgrade that never began, until something else happens, also on the command line."""
        if self._not_started is None:
            return None
        answer, before = self._not_started
        if found.active or self._waits(found) or (found.state in FINAL and self._result_key(found) != before):
            self._not_started = None
            return None
        return answer

    def _silent(self, status: dict) -> bool:
        beat = _time(status.get("heartbeat"))
        # a clock that was set back must not hide that nobody is there any more
        return beat is None or abs(self.now() - beat) >= timedelta(seconds=SILENT_SECONDS)

    @staticmethod
    def _result_key(found: Found) -> tuple:
        return tuple(str(found.status.get(name)) for name in ("state", "tag", "started_at", "finished_at"))

    def _note_result(self, found: Found) -> None:
        """One audit entry for each upgrade that ended, also when this server was not there at the time."""
        if found.active or found.state not in FINAL:
            return
        key = json.dumps(self._result_key(found))
        if self.ctx.db.get_setting("update_result") == key:
            return
        self.ctx.db.set_setting("update_result", key)
        self.ctx.audit.log("system", "update.result", {
            name: found.status[name] for name in ("state", "tag", "from_version", "message", "warnings")
            if found.status.get(name)})

    # -- for the browser -------------------------------------------------------------------------
    def storage_note(self) -> dict:
        """For the dialog that asks for the upgrade: how much of the backup would be empty space, and whether that
        is given back first."""
        if self._storage is None:
            return {"empty_bytes": 0, "first": False}
        database = self._storage.status_of_database()
        return {"empty_bytes": database["free_bytes"] if database["worth_it"] else 0, "first": self._storage.due_before_upgrade()}

    def status(self) -> dict:
        """The status file, and what this server knows about it."""
        found = self.look()
        state, source = found.state, found.status
        command = RECOVER_COMMAND if found.active and self._interrupted else ""
        if self._started is not None and not found.active:
            state, source = "starting", {"tag": self._started[1], "from_version": self.version()}
            if self.monotonic() >= self._started[0]:
                command = LOG_COMMAND           # it takes longer than it should
        elif (never_began := self._never_began(found)) is not None:
            state, source, command = never_began["state"], never_began, never_began["command"]
        out: dict[str, Any] = {name: source[name] for name in (
            "tag", "version", "from_version", "started_at", "finished_at", "message", "requested_at", "deadline",
            "heartbeat") if isinstance(source.get(name), str)}
        for name in ("warnings", "details", "lines"):
            value = source.get(name)
            out[name] = [line for line in value if isinstance(line, str)] if isinstance(value, list) else []
        if state == "waiting":
            if self._waits(found):
                # root can have replaced the wait that this server knows by another one a moment ago
                wait = self._wait if self._wait and self._wait[:2] == self._wait_key(source) else None
                out["resumed"] = wait is not None and wait.resumed
                out["starts_in"] = max(0, round(wait.not_before - self.monotonic())) if wait else 0
                out["running"] = self.ctx.runtime.busy_programs()
                # What it waits for when no program works: "space" (given back first) or "tidying" (being finished).
                out["preparing"] = "space" if self._preparing else "tidying" if self._tidying() else ""
            else:
                state = "cancelled"
        if state == "cancelled":
            out["message"] = self._drop_reason(source)
        if state == "left":
            state = "failed"
            out["message"] = "This upgrade did not finish, and nothing is working on it any more."
        out["state"] = state or "none"
        out["active"] = state in ("waiting", "starting") or found.active
        out["frozen"] = found.frozen
        out["interrupted"] = found.active and self._interrupted
        if command:
            out["command"] = command
        out["installed"] = self.version()
        if self._policy is not None:            # so that another page sees that somebody used the switch
            out["web_upgrades"] = self._policy[1]["allowed"]
        return out


# -- routes ------------------------------------------------------------------------------------
async def get_update(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    updates: Updates = ctx.updates
    installed = updates.installed()
    return json_response({
        "installed": installed,
        "policy": await updates.policy(),
        "last_check": updates.last_check,
        "launcher": updates.launcher_note(installed),
        "running": ctx.runtime.busy_programs(),
        "storage": updates.storage_note(),
        "status": updates.status(),
    })


async def post_check(request: web.Request) -> web.Response:
    return json_response({"last_check": await get_ctx(request).updates.check()})


async def post_apply(request: web.Request) -> web.Response:
    updates: Updates = get_ctx(request).updates
    data = await read_json(request)
    if data.get("confirm") is not True:
        raise ApiError(400, "An upgrade has to be confirmed.")
    tag, running = data.get("tag"), data.get("running", "refuse")
    if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
        raise ApiError(400, "tag must be a release like v1.2.3")
    if running not in ("refuse", "wait", "stop"):
        raise ApiError(400, "running must be 'refuse', 'wait' or 'stop'")
    await updates.apply(tag, running)
    return json_response({"status": updates.status()}, status=202)


async def post_cancel(request: web.Request) -> web.Response:
    updates: Updates = get_ctx(request).updates
    await updates.cancel()
    return json_response({"status": updates.status()})


async def post_web(request: web.Request) -> web.Response:
    """Switch upgrades from this page on or off. On has to be confirmed; off is always possible."""
    ctx = get_ctx(request)
    data = await read_json(request)
    if "on" not in data:
        raise ApiError(400, "on is required")
    on = as_bool(data, "on")
    if on:
        require_switch_host(request)
        if data.get("confirm") is not True:
            raise ApiError(400, "Switching this on has to be confirmed.")
        refuse_while_frozen(ctx)        # on and off differ only in the body, so auth.py lets both through
    return json_response({"policy": await ctx.updates.switch_web(on)})


def require_switch_host(request: web.Request) -> None:
    """See HostPolicy.allows_switch. Where the grid is its own machine, its name is how people reach it."""
    ctx = get_ctx(request)
    if ctx.updates.platform() in ("lima", "wsl") and not ctx.host_policy.allows_switch(request.headers.get("Host")):
        port = (request.headers.get("Host") or "").rpartition(":")[2]
        raise ApiError(403, "Open this page with the address Cybertron showed you, for example http://localhost:%s, and "
                            "try again." % (port if port.isdigit() else 7717))


async def get_features(request: web.Request) -> web.Response:
    """Which features somebody has locked on this computer; null when that cannot be read."""
    try:
        locks = (await get_ctx(request).gridctl.run("feature-lock")).get("locks")
    except GridctlError:
        locks = None
    return json_response({"locks": locks if isinstance(locks, dict) else None})


async def get_status(request: web.Request) -> web.Response:
    return json_response(get_ctx(request).updates.status())


def setup_routes(app: web.Application) -> None:
    app.router.add_get("/api/update", get_update)
    app.router.add_post("/api/update/check", post_check)
    app.router.add_post("/api/update/apply", post_apply)
    app.router.add_post("/api/update/cancel", post_cancel)
    app.router.add_post("/api/update/web", post_web)
    app.router.add_get("/api/update/status", get_status)
    app.router.add_get("/api/features", get_features)
