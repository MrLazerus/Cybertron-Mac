"""Use GPU: the control server's half (SPEC section 14).

The GPU belongs to the computer Cybertron runs on. A small service there does the work; this module asks it. What it
has to go by is a folder in memory that only root writes:

    offer.json      what this computer can do and what would be installed
    beside.json     a fresh random value, and through its time the last sign of life of the helper
    progress.json   how far the last request is
    key             exists only while Use GPU is on
    link/link.sock  the signed connection to the service

Three things are never up to this process: installing, turning on and allowing it again after a halt. For those it
leaves one line with ``gridctl gpu-request``, and the computer decides. Turning off works from both sides.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from cybertron_common import hostgpu, paths
from cybertron_common.hostgpu import HostGpuError

from . import serialize
from .api_update import _older
from .api_util import ApiError, maintenance
from .gridctl import GridctlError

log = logging.getLogger("cybertron.gpu")

UI_AVAILABLE = True
# The signed files for the computer that came with the installed version (gridctl gpu-host-bundle hands them over).
# Without them nothing is asked for.
HOST_FILES = paths.INSTALL_DIR / "hostgpu" / "host-bundle.tar"

POLL_SECONDS = 5.0              # also the sign of life the service waits for
HEARD_SECONDS = 120             # the helper writes beside.json far more often
ANSWER_SECONDS = 20.0
OFF_SECONDS = 5.0               # so long a stop waits for an answer before it goes on without one
LINKED_SECONDS = 30.0
SILENT_SECONDS = 600.0
UNCLEAR_SECONDS = 120.0         # so long a job without an answer can still turn up at the service
FACTS_SECONDS = 10.0
REQUEST_SECONDS = 120.0
NONCE_SECONDS = 10.0            # so long the computer may take to publish a new one after a request
AGAIN_PER_HOUR = 3              # so often it is turned on again after the service went away by itself
ENDED_PHASES = ("done", "failed", "stopped")
UNCLEAR = "sending"             # state of a row in gpu_jobs while nobody knows whether the service took the job
JOBS_SHOWN = 100
# What the log says about a request: it was left, it is done, it did not work.
ENTRIES = {
    "on": ("gpu.on_requested", "gpu.setup_finished", "gpu.setup_failed"),
    "test": ("gpu.test_requested", "gpu.test_passed", "gpu.test_failed"),
    "model-add": ("gpu.model_add_requested", "gpu.model_added", "gpu.model_add_failed"),
    "model-remove": ("gpu.model_remove_requested", "gpu.model_removed", "gpu.model_remove_failed"),
    "converter-add": ("gpu.converter_requested", "gpu.converter_added", "gpu.converter_failed"),
    "remove-install": ("gpu.remove_requested", "gpu.install_removed", "gpu.remove_failed"),
    "clear-halt": ("gpu.clear_halt_requested", "gpu.halt_cleared", "gpu.clear_halt_failed"),
    "host-update": ("gpu.host_update_requested", "gpu.host_updated", "gpu.host_update_failed"),
}
# A test that ended with one of these has not run.
NOT_TESTED = ("busy", "job", "first", "limit", "changed", "locked", "halted", "sudo", "early")

OTHER_DEVICES = ("It works on a Mac with an Apple chip (M1 or newer) and at least %d GB of memory, with Cybertron installed "
                 "on that Mac." % hostgpu.MIN_MEMORY_GB)


class GpuError(ApiError):
    """One plain sentence, for the page and for a program."""

    def __init__(self, message: str, code: str = "gpu_unavailable", status: int = 409):
        super().__init__(status, message, code=code)


class GpuSilent(GpuError):
    """No answer, or none that can be trusted."""


@dataclass
class Seen:
    """What the folder says."""
    offer: dict | None = None
    offer_digest: str = ""
    offer_problem: str = ""
    beside: dict | None = None
    heard: float = 0.0              # time.time() of the last beside.json
    progress: dict | None = None
    key: bytes | None = None


def _read(path: Path, limit: int) -> tuple[bytes, float] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        raw = handle.read(limit + 1) if stat.S_ISREG(info.st_mode) else b""
    return (raw, info.st_mtime) if 0 < len(raw) <= limit else None


def _count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2 ** 53


def _beside(raw: bytes) -> dict | None:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    good = (isinstance(data, dict) and isinstance(data.get("nonce"), str) and hostgpu.HEX32.fullmatch(data["nonce"])
            and _count(data.get("free_gb")) and _count(data.get("memory_in_use_gb")))
    if not good:
        return None
    return {**{key: data[key] for key in ("nonce", "free_gb", "memory_in_use_gb")},
            "ended": data["ended"] if data.get("ended") in ("owner", "failed") else ""}


def read_folder(folder: Path) -> Seen:
    seen = Seen()
    if found := _read(folder / "offer.json", hostgpu.OFFER_BYTES):
        try:
            seen.offer, seen.offer_digest = hostgpu.check_offer(found[0])
        except (HostGpuError, RecursionError) as exc:
            seen.offer_problem = str(exc) if isinstance(exc, HostGpuError) else "The list of this computer could not be read."
    if found := _read(folder / "beside.json", 4096):
        seen.beside = _beside(found[0])
        seen.heard = found[1] if seen.beside else 0.0
    if found := _read(folder / "progress.json", 4096):
        with contextlib.suppress(HostGpuError, RecursionError):
            seen.progress = hostgpu.check_progress(found[0])
    if found := _read(folder / "key", 80):
        text = found[0].decode("ascii", "replace").strip()
        seen.key = bytes.fromhex(text) if hostgpu.HEX64.fullmatch(text) else None
    return seen


def socket_in_order(folder: Path) -> bool:
    """Programs must not be able to put their own socket here, so look at who could have: the folder belongs to root, only
    its owner writes to it, others get into neither, and the socket was given to this account."""
    me = os.geteuid()
    try:
        top, link, sock = os.lstat(folder), os.lstat(folder / "link"), os.lstat(folder / "link" / "link.sock")
    except OSError:
        return False
    return (stat.S_ISDIR(top.st_mode) and top.st_uid in (0, me) and not top.st_mode & 0o027
            and stat.S_ISDIR(link.st_mode) and not link.st_mode & 0o067
            and stat.S_ISSOCK(sock.st_mode) and sock.st_uid == me)


class Link:
    """One connection to the service, one question at a time."""

    def __init__(self, folder: Path):
        self.folder = folder
        self._lock = asyncio.Lock()
        self._open: tuple[asyncio.StreamReader, asyncio.StreamWriter, hostgpu.Seal] | None = None
        self._key = b""
        self._closes = 0

    async def ask(self, key: bytes, verb: str, body: bytes = b"", *, timeout: float = ANSWER_SECONDS,
                  check: Callable[[], None] | None = None, **fields: Any) -> tuple[dict, bytes]:
        """(content, body) of the one answer. GpuSilent: there was none. GpuError: the service said no. ``check`` is called
        right before the question is sent, because it can have waited for others, and raises when it must not be sent any more."""
        try:
            async with asyncio.timeout(timeout):
                async with self._lock:
                    try:
                        answer, data = await self._talk(key, {"verb": verb, **fields}, body, check)
                    except BaseException:
                        self.close()        # an answer that comes late must not be taken for the next one
                        raise
        except (OSError, EOFError, ValueError, asyncio.LimitOverrunError, HostGpuError) as exc:    # TimeoutError is an OSError
            log.info("no answer from the GPU service to %s: %s", verb, type(exc).__name__)
            raise GpuSilent("The GPU part of this computer does not answer.", "gpu_not_linked") from None
        if answer.get("ok") is not True:
            code = answer.get("code")
            raise GpuError(hostgpu.clean_text(str(answer.get("error") or "The GPU part of this computer refused."), 500),
                           code if isinstance(code, str) and re.fullmatch("[a-z_]{1,40}", code) else "gpu_refused")
        return answer, data

    async def _talk(self, key: bytes, content: dict, body: bytes, check: Callable[[], None] | None) -> tuple[dict, bytes]:
        # close() can come from somebody else at every await, so this keeps what it began with and then finds its end.
        if self._open is None or self._key != key:
            await self._connect(key)
        reader, writer, seal = self._open
        if check is not None:
            check()
        writer.write(seal.seal(content, body))
        await writer.drain()
        head = hostgpu.parse_head(await reader.readuntil(b"\n"))
        data = await reader.readexactly(head["size"])
        return seal.open(head, data), data

    async def _connect(self, key: bytes) -> None:
        self.close()
        closes = self._closes
        if not await asyncio.to_thread(socket_in_order, self.folder):
            raise FileNotFoundError
        reader, writer = await asyncio.open_unix_connection(
            str(self.folder / "link" / "link.sock"), limit=hostgpu.HEAD_BYTES + 1)
        try:
            hello = json.loads(await reader.readuntil(b"\n"))
            if (not isinstance(hello, dict) or hello.get("hello") != hostgpu.INTERFACE
                    or not hostgpu.HEX64.fullmatch(str(hello.get("nonce")))):
                raise HostGpuError("This is not Cybertron's GPU service.")
            theirs, own = hello["nonce"], secrets.token_hex(hostgpu.NONCE_BYTES)
            writer.write(hostgpu.canonical({"nonce": own, "mac": hostgpu.hello_mac(key, "server", theirs, own)}) + b"\n")
            await writer.drain()
            proof = json.loads(await reader.readuntil(b"\n"))
            if not isinstance(proof, dict) or not hostgpu.same(proof.get("mac"), hostgpu.hello_mac(key, "host", theirs, own)):
                raise HostGpuError("This is not the GPU service that was set up.")
            if closes != self._closes:          # turned off meanwhile: this connection must not outlive that
                raise ConnectionAbortedError
        except BaseException:
            writer.close()
            raise
        self._open, self._key = (reader, writer, hostgpu.Seal(key, "server", theirs, own)), key

    def close(self) -> None:
        was, self._open, self._key = self._open, None, b""
        self._closes += 1
        if was is not None:
            was[1].close()


_JOB_TEXTS = ("program", "created_at", "started_at", "finished_at", "model", "name", "unit", "approval", "digest",
              "resumed_from")
_JOB_NUMBERS = ("place", "step", "steps", "minutes_left")


def clean_job(job: object) -> dict | None:
    """A job as the service tells it, with nothing in it that is not of the expected kind."""
    if (not isinstance(job, dict) or not hostgpu.ID.fullmatch(str(job.get("id"))) or job.get("tool") not in hostgpu.TOOLS
            or job.get("state") not in hostgpu.JOB_STATES):
        return None
    out = {"id": job["id"], "tool": job["tool"], "state": job["state"]}
    out |= {key: job[key][:80] if isinstance(job.get(key), str) else "" for key in _JOB_TEXTS}
    for key in _JOB_NUMBERS:
        value = job.get(key)
        out[key] = value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 2 ** 53 else None
    metrics = job.get("metrics") if isinstance(job.get("metrics"), dict) else {}
    out["metrics"] = {str(key)[:40]: value for key, value in list(metrics.items())[:40]
                      if isinstance(value, (int, float, bool)) and -1e18 < value < 1e18}
    out |= {key: hostgpu.clean_text(job.get(key) or "") for key in ("error", "paused_reason")}
    return out


class Gpu:
    """``ctx.gpu``"""

    def __init__(self, ctx: Any):
        from .gpu_tools import GpuTools     # these two need the errors of this module
        from .gpu_units import Units

        self.ctx, self.db = ctx, ctx.db
        self.link = Link(paths.RUN_DIR.parent / "cybertron-hostgpu")
        self.simulation: Any = None
        self.seen = Seen()
        self.shake: dict | None = None      # what the service said about itself in this connection
        self.shake_problem = ""
        self.jobs: list[dict] = []
        self.usage: dict = {}
        self.sudo_programs: list[str] = []
        self.locked = False
        self.sudo_block = False             # from before a program gets sudo until a new connection was checked
        self.tools, self.units = GpuTools(self), Units(ctx.db)
        self._started = time.time()
        self._answered = 0.0
        self._key_known = b""               # the key whose connection was checked
        self._key_since = 0.0
        self._dead: set[bytes] = set()      # keys that were given up; their file can be there for a moment longer
        self._pending: tuple[str, str, float] | None = None
        self._failed = self._failed_verb = ""       # a request that nobody took
        self._asked: dict[str, tuple[str, dict]] = {}       # id of a request -> its verb, and what the log says about it
        self._spent = ""                    # the nonce of the last request; the next one needs another
        self._left: dict | None = None      # progress of a helper that went away in the middle
        self._key_seen = 0.0                # time.time() of the last look that found a connection
        self._again: list[float] = []       # when it was turned on again after the service went away
        self._gave_up = False
        self._facts_at = -1e9
        self._progress_mark: tuple | None = None
        self._shown = ""
        self._resumed = self._update_asked = False
        self._task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self._pay_lock, self._look_lock, self._switch_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
        self._stops = 0                     # how often something was ended; what began before that must not go on
        self._cutting = 0
        self._sending: set[str] = set()     # approvals of jobs that are on their way to the service right now

    # -- life ------------------------------------------------------------------------------------
    async def start(self) -> None:
        await asyncio.to_thread(self.tools.clear_spool)
        if getattr(self.ctx, "fake", False) and os.environ.get("CYBERTRON_FAKE_GPU", "") == "1":
            from .gpu_fake import Simulation

            await self.simulate(Simulation(self.ctx.gridctl.backend))
        self._task = asyncio.get_running_loop().create_task(self._poll())

    async def simulate(self, simulation: Any) -> None:
        """Use a simulated computer instead of this one (development and tests)."""
        self.simulation = simulation
        await simulation.start()
        self.link = Link(simulation.folder)

    async def close(self) -> None:
        tasks = [task for task in (self._task, *self._background) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.link.close()
        if self.simulation is not None:
            await self.simulation.close()

    async def _poll(self) -> None:
        while True:
            try:
                await self.tick()
            except GridctlError as exc:
                log.warning("looking after the GPU: %s", exc)
            except Exception:
                log.exception("looking after the GPU failed")
            await asyncio.sleep(POLL_SECONDS if self._pending is None else 1.0)

    def later(self, coroutine: Any) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._ended)
        return task

    def _ended(self, task: asyncio.Task) -> None:
        self._background.discard(task)
        if not task.cancelled() and (problem := task.exception()) is not None and not isinstance(problem, GpuError):
            log.error("work for the GPU failed", exc_info=problem)      # whoever waited for it can be gone

    async def tick(self) -> None:
        await self.look()
        if self.seen.key is not None:
            await self._ask_state()
        elif self._key_known:
            self._forget_link()
        elif not maintenance(self.ctx):
            self.units.away()               # also when it was turned off while this server did not run
        if self.linked:
            self._resumed = True            # the computer has turned it on again by itself, or it was never off
        if not maintenance(self.ctx):
            self._note_end()
            if self._fresh() and not any(job["state"] not in hostgpu.JOB_ENDED for job in self.jobs):
                await self._after_start()   # new files end the connection, so not while a job runs or waits
        self._tell()

    async def look(self) -> None:
        """Read the folder again."""
        async with self._look_lock:         # or a slow look could put back what was there before a later one
            seen = await asyncio.to_thread(read_folder, self.link.folder)
            if seen.key in self._dead:
                seen.key = None
            self.seen = seen
            if seen.key is not None:
                self._key_seen = time.time()
            self._note_progress()
            if seen.progress is not None and seen.progress["phase"] not in ENDED_PHASES and (
                    seen.progress == self._left or not self._fresh()):
                self._left, seen.progress = seen.progress, None     # nobody works on it, also when another helper comes

    def _note_progress(self) -> None:
        progress = self.seen.progress
        if self._pending is not None:
            verb, request, at = self._pending
            if progress is not None and progress["request"] == request:
                self._pending = None
            elif time.monotonic() - at > REQUEST_SECONDS:
                self._pending, self._failed_verb, self._spent = None, verb, ""
                self._failed = "%s did not take the request. Open the Cybertron app once, then try again." % self.here(True)
                self._finished(request, "failed", "untaken")
        if maintenance(self.ctx):
            return                          # the first look after it notes what has happened
        mark, before = (progress["request"], progress["phase"]) if progress else ("", "done"), self._progress_mark
        self._progress_mark = mark
        if before is None or before == mark or not mark[0]:
            return                          # the first look after a start tells nothing new
        self._failed, verb = "", self._verb(mark[0])
        if verb == "off":
            return
        if verb in ("", "on") and (before[0] != mark[0] or before[1] in ENDED_PHASES):
            self._audit("gpu.setup_started", {"request": mark[0]})
        if mark[1] in ENDED_PHASES:
            self._finished(mark[0], mark[1], progress["failure"])

    def _verb(self, request: str) -> str:
        """"": it was left before this server started, or somebody asked at the computer itself."""
        return self._asked.get(request, ("", {}))[0]

    def _finished(self, request: str, phase: str, failure: str) -> None:
        verb, detail = self._asked.get(request, ("", {}))
        _, done, failed = ENTRIES.get(verb, ENTRIES["on"])
        if phase == "done":
            self._audit(done, {"request": request, **detail})
        else:
            self._audit(failed, {"request": request, **detail, "failure": failure or "stopped"})
        if verb == "test" and phase != "stopped" and failure not in (*NOT_TESTED, "untaken"):
            self._note_test(phase == "done", "The test passed." if phase == "done" else hostgpu.FAILURES.get(failure, hostgpu.FAILURES["test"]))

    def _note_test(self, passed: bool, message: str) -> None:
        self.db.set_setting("gpu_last_test", serialize.dumps({"ok": passed, "at": serialize.now_iso(), "message": message}))

    def _why_off(self) -> str:
        """Why it is off, as the computer says: "owner", "failed" or "". Only what it has said since the last connection."""
        if self.seen.key is not None or not self._fresh() or self.seen.heard <= self._key_seen:
            return ""
        return self.seen.beside["ended"]

    def _note_end(self) -> None:
        """Turned off or stopped at the computer itself: that ends the wish as an Off on the page does."""
        halted = self.seen.key is None and self.seen.offer is not None and self.seen.offer["situation"] == "halted"
        if (halted or self._why_off() == "owner") and self.db.get_setting("gpu_was_on") == "1":
            self._want(False)
            self._audit("gpu.mode_off", {"why": "halted" if halted else "turned off at the computer itself"})

    async def facts(self, fresh: bool = False) -> None:
        """Ask root which running programs have sudo, and whether Use GPU is locked."""
        if not fresh and time.monotonic() - self._facts_at < FACTS_SECONDS:
            return
        status, features = await asyncio.gather(self.ctx.gridctl.run("gpu-link", "status"), self.ctx.gridctl.run("feature-lock"))
        names = status.get("sudo_programs")
        self.sudo_programs = [str(name) for name in names] if isinstance(names, list) else []
        locked = bool((features.get("locks") or {}).get("gpu"))
        if locked and not self.locked:
            self._audit("gpu.lock_seen", {})
        self.locked, self._facts_at = locked, time.monotonic()

    def _is_locked(self) -> bool:
        """On the machine of the programs, or on this computer itself."""
        return self.locked or bool(self.seen.offer and self.seen.offer["situation"] == "locked")

    def look_again(self) -> None:
        """A program got or lost sudo, or was started or stopped: the page shows who is in the way."""
        self._facts_at = -1e9
        if self._fresh():
            self.later(self._show_facts())

    async def _show_facts(self) -> None:
        with contextlib.suppress(GridctlError):
            await self.facts(fresh=True)
            self._tell()

    def _fresh(self) -> bool:
        """The helper was heard within two minutes. A clock that was set back must not make it look alive for hours."""
        return self.seen.beside is not None and -5 <= time.time() - self.seen.heard <= HEARD_SECONDS

    @property
    def linked(self) -> bool:
        return (self.seen.key is not None and self.shake is not None and self.seen.key == self._key_known
                and time.monotonic() - self._answered < LINKED_SECONDS)

    # -- the connection --------------------------------------------------------------------------
    async def ask(self, verb: str, body: bytes = b"", *, timeout: float = ANSWER_SECONDS,
                  check: Callable[[], None] | None = None, **fields: Any) -> tuple[dict, bytes]:
        if self.seen.key is None:
            raise GpuSilent("Use GPU is off.", "gpu_off")
        return await self.link.ask(self.seen.key, verb, body, timeout=timeout, check=check, **fields)

    async def _ask_state(self) -> None:
        key = self.seen.key
        if key is None or self._cutting:
            return
        if key != self._key_known:
            # gridctl has looked when it let the connection through. Once more, because that was some seconds ago.
            await self.facts(fresh=True)
            if self.sudo_programs or self.locked:
                await self.cut("sudo" if self.sudo_programs else "locked")
                return
            if key in self._dead or self._cutting:
                return
            self._key_known, self._key_since, self.sudo_block = key, time.monotonic(), False
            self._answered, self.shake = 0.0, None
        else:
            await self.facts()
            if self.locked:
                await self.cut("locked")
                return
        try:
            await self._pay()
            answer, _ = await self.link.ask(key, "state")
            if key in self._dead:
                return
            self._take_state(answer)
        except GpuSilent:
            if time.monotonic() - max(self._answered, self._key_since) > SILENT_SECONDS:
                self._audit("gpu.mode_off", {"why": "no answer"})
                await self.cut("silent", ask=False)
        except GpuError as exc:
            self.shake, self.shake_problem = None, exc.message

    def _take_state(self, answer: dict) -> None:
        try:
            shake = hostgpu.check_handshake(answer.get("handshake"))
        except HostGpuError as exc:
            self.shake, self.shake_problem = None, str(exc)
            return
        before, self._answered = self.shake, time.monotonic()
        jobs = answer.get("jobs") if isinstance(answer.get("jobs"), list) else []
        jobs = [job for job in map(clean_job, jobs) if job is not None]
        if maintenance(self.ctx):           # nothing may be written: a new session or a halt is taken when that is over
            if before is None or (before["session"], before["state"] == "halted") == (shake["session"], shake["state"] == "halted"):
                self.shake, self.shake_problem, self.jobs = shake, "", jobs[-JOBS_SHOWN:]
            return
        self.shake, self.shake_problem = shake, ""
        if shake["state"] in ("on", "paused") and not self._cutting:
            self._note_on()
        if before is not None and before["session"] != shake["session"]:
            self.expire()                   # the owner said yes to something the service no longer knows about
        if self.db.get_setting("gpu_session") != shake["session"]:
            self.db.set_setting("gpu_session", shake["session"])
            self._audit("gpu.mode_on", {"session": shake["session"], "backend": shake["backend"]})
            if (shake["checked"] or {}).get("passed"):      # turning it on tests this computer as well
                self._note_test(True, "The test passed.")
        if shake["state"] == "halted" and (before is None or before["state"] != "halted"):
            self.expire()
            self._audit("gpu.halt_seen", {})
        usage = answer.get("usage") if isinstance(answer.get("usage"), dict) else {}
        self.usage = {key: int(usage[key]) if isinstance(usage.get(key), (int, float)) and 0 <= usage[key] < 2 ** 53 else 0
                      for key in ("gpu_seconds_today", "jobs_today", "workspace_bytes")}
        self.take_jobs(jobs)

    def _note_on(self) -> None:
        """It is on, whoever did it: only now it is the owner's wish, and a request for it that nobody took is settled."""
        self._gave_up = False
        if self._pending is not None and self._pending[0] == "on":
            self._pending = None
        if self._failed_verb == "on":
            self._failed = self._failed_verb = ""
        self._want(True)

    def _forget_link(self) -> None:
        if self._key_known:
            self.expire()
        self.link.close()
        if not maintenance(self.ctx):       # else the first look after it does this
            self.units.away()
        self.shake, self.shake_problem, self.jobs, self.usage, self._key_known = None, "", [], {}, b""

    async def cut(self, why: str, *, ask: bool = True) -> bool:
        """End it from this side, whatever works. Returns whether the service itself has said yes."""
        self._stops += 1
        self._cutting += 1                  # from here on no program can start anything
        try:
            async with self._switch_lock:   # the end of this must not remove a connection that was asked for after it
                return await self._cut(why, ask)
        finally:
            self._cutting -= 1

    async def _cut(self, why: str, ask: bool) -> bool:
        self.expire()
        await self.look()
        key, answered = self.seen.key, False
        try:
            await self._leave("off")
        except GpuError as exc:
            log.warning("the request to turn the GPU off could not be left: %s", exc)
        if key is not None:
            if ask:
                try:
                    await self.link.ask(key, "off", timeout=OFF_SECONDS)
                    answered = True
                except GpuError:
                    pass
            self._dead.add(key)
            self.seen.key = None
        removed = True
        try:
            await self.ctx.gridctl.run("gpu-link", "off")
        except GridctlError as exc:
            removed = False
            log.warning("the connection to the GPU could not be removed: %s", exc)
        self._forget_link()
        if why == "user":
            self._pending = None            # of a request to turn it on that was left a moment before
        log.info("the GPU was disconnected (%s)", why)
        self._tell()
        # It can be gone although nobody said so: "off" goes more than one way, and the service may have been quicker.
        if not answered and not removed and key is not None and await self._listens():
            raise GpuError("Use GPU could not be turned off completely. Restart this computer if it does not say \"off\" soon.")
        return answered or key is None

    def expire(self) -> None:
        """Nobody can say yes any more to what was asked before."""
        ender = getattr(self.ctx.runtime, "expire_gpu_approvals", None)
        if ender is not None:
            ender()

    # -- jobs ------------------------------------------------------------------------------------
    def take_jobs(self, jobs: list[dict]) -> None:
        self.jobs = jobs[-JOBS_SHOWN:]
        known = {job["id"]: job for job in jobs}
        approvals = {job["approval"]: job for job in jobs if job["approval"]}
        self._find_unclear(approvals)
        self.units.look(approvals, {row["approval"] for row in self.db.q("SELECT approval FROM gpu_jobs WHERE state=?", (UNCLEAR,))})
        for row in self.db.q("SELECT job, program_slug, tool, state FROM gpu_jobs WHERE state NOT IN ('done','failed','cancelled','lost',?)", (UNCLEAR,)):
            job = known.get(row["job"])
            state = job["state"] if job else "lost"
            if state == row["state"]:
                continue
            self.db.x("UPDATE gpu_jobs SET state=?, detail=?, updated_at=? WHERE job=?", (
                state, serialize.dumps({"metrics": job["metrics"] if job else {}}), serialize.now_iso(), row["job"]))
            if state in (*hostgpu.JOB_ENDED, "lost"):
                self._audit("gpu.job_finished", {"job": row["job"], "program": row["program_slug"], "tool": row["tool"], "state": state})

    def _find_unclear(self, approvals: dict[str, dict]) -> None:
        """Jobs whose answer got lost: the service has them, and then they belong to the program that asked, or it does not."""
        for row in self.db.q("SELECT approval, program_slug, tool, digest, updated_at FROM gpu_jobs WHERE state=?", (UNCLEAR,)):
            approval = row["approval"]
            if approval in self._sending:
                continue
            job = approvals.get(approval)
            if job is not None and (job["program"], job["tool"], job["digest"]) == (row["program_slug"], row["tool"], row["digest"]):
                self._accepted(approval, job)
                self._audit("gpu.job_started", {"job": job["id"], "program": row["program_slug"], "tool": row["tool"]})
            elif not serialize.now_iso_ago(UNCLEAR_SECONDS) < row["updated_at"] <= serialize.now_iso():
                self._not_taken(approval)

    def _accepted(self, approval: str, job: dict) -> None:
        self.db.x("UPDATE gpu_jobs SET job=?, name=?, model=?, state=?, updated_at=? WHERE job=? AND state=?",
                  (job["id"], job["name"], job["model"], job["state"], serialize.now_iso(), approval, UNCLEAR))

    def _not_taken(self, approval: str) -> None:
        with self.db.tx():
            self.db.x("DELETE FROM gpu_jobs WHERE job=? AND state=?", (approval, UNCLEAR))
            self.units.drop(approval)

    def owns(self, program: dict, job_id: str) -> bool:
        """By name and time of creation: the id of a deleted program can be given to another one."""
        return self.db.one("SELECT 1 AS n FROM gpu_jobs WHERE job=? AND program_slug=? AND program_created=?",
                           (job_id, program["slug"], program["created_at"])) is not None

    async def submit(self, program: dict, tool: str, arguments: dict, approval: str, digest: str, *, minutes: float = 0,
                     started: Callable[[dict], None] | None = None) -> dict:
        """Hand in a job the owner has approved. It is written down first, so that it has an owner and counts for its unit
        also when the answer gets lost. Whoever stops waiting does not stop this: what is half said would leave everybody in
        doubt, and the order to end all jobs comes after it. ``started`` is called with the job the service took."""
        stops, now = self._stops, serialize.now_iso()

        def still() -> None:
            self.require()
            if stops != self._stops:
                raise GpuError("Everything on the GPU was stopped in the meantime, so the job was not started.", "gpu_off")
        still()
        with self.db.tx():
            if arguments.get("unit"):
                self.units.reserve(approval, self.units.room(program, arguments["unit"], minutes)["id"], tool, minutes)
            self.db.x("INSERT INTO gpu_jobs(job, program_slug, program_created, program_name, tool, name, model, state, approval, digest, detail, "
                      "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'{}',?,?)",
                      (approval, program["slug"], program["created_at"], program["name"], tool, arguments.get("name") or "",
                       arguments.get("model") or "", UNCLEAR, approval, digest, now, now))
        self._sending.add(approval)
        task = self.later(self._submit(approval, still, started, program=program["slug"], created=program["created_at"], tool=tool,
                                       arguments=arguments, approval=approval, digest=digest))
        return await asyncio.shield(task)

    async def _submit(self, key: str, still: Callable[[], None], started: Callable[[dict], None] | None, **fields: Any) -> dict:
        sent = False

        def check() -> None:
            nonlocal sent
            still()
            sent = True
        try:
            answer, _ = await self.ask("submit", check=check, **fields)
            job = clean_job(answer.get("job"))
            if job is None:
                raise GpuSilent("The GPU part of this computer gave an answer that Cybertron does not understand.", "gpu_not_linked")
            self._accepted(key, job)
            self.jobs = [one for one in self.jobs if one["id"] != job["id"]] + [job]
            if started is not None:
                started(job)
            self._tell()
            return job
        except GpuSilent as exc:
            if not sent:
                self._not_taken(key)
                raise
            raise GpuSilent(exc.message + " It is not known yet whether it took the job. Look for it in a few minutes, before you ask "
                            "for the same again.", exc.code) from None
        except GpuError:
            self._not_taken(key)
            raise
        finally:
            self._sending.discard(key)

    async def cancel_job(self, slug: str, job_id: str) -> dict:
        if not hostgpu.ID.fullmatch(slug) or not hostgpu.ID.fullmatch(job_id):
            raise GpuError("There is no such job.", "gpu_job_unknown", 404)
        answer, _ = await self.ask("cancel", program=slug, job=job_id)
        job = clean_job(answer.get("job"))
        if job is not None:
            self.jobs = [job if one["id"] == job["id"] else one for one in self.jobs]
            self._tell()
        return job or {"id": job_id, "state": "cancelled"}

    def digest(self, program: dict, tool: str, arguments: dict) -> str:
        """``arguments``: those of hostgpu.host_arguments()."""
        return hostgpu.params_digest(tool, arguments, program["slug"], program["created_at"], self.shake["backend"],
                                     self.shake["device"]["name"])

    def measured(self, tool: str, model: str) -> dict | None:
        """What the last finished job of this kind with this model has needed."""
        row = self.db.one("SELECT detail FROM gpu_jobs WHERE tool=? AND model=? AND state='done' ORDER BY updated_at DESC LIMIT 1", (tool, model))
        metrics = serialize.loads(row["detail"], {}).get("metrics") if row else None
        return metrics or None

    # -- what stops it ------------------------------------------------------------------------------
    def _kill_on(self) -> bool:
        return bool(getattr(self.ctx.runtime, "kill", False)) or self.db.get_setting("kill", "0") == "1"

    def require(self) -> None:
        """Before a program starts something, and again after the owner has said yes."""
        if self._kill_on() or self._owed():
            raise GpuError("The kill switch is on, or the GPU jobs are still being ended because of it.", "gpu_off")
        if self._cutting:
            raise GpuError("Use GPU is being turned off.", "gpu_off")
        if self.locked:
            raise GpuError("Use GPU is locked on this computer.", "locked", 403)
        if self.sudo_block:
            raise GpuError("Use GPU is off, because a program has sudo or is being given it.", "gpu_sudo_block")
        if self.seen.key is None:
            raise GpuError("Use GPU is off. The user can turn it on in Settings.", "gpu_off")
        if not self.linked:
            raise GpuError(self.shake_problem or "The GPU part of this computer does not answer at the moment.", "gpu_not_linked")
        state = self.shake["state"]
        if state not in ("on", "paused"):
            raise GpuError(self.shake["reason"] or "Use GPU is off.",
                           {"halted": "gpu_halted", "off": "gpu_off"}.get(state, "gpu_unavailable"))

    async def before_sudo(self, slug: str) -> None:
        """A program with sudo is root where the connection ends, and could use it. So the connection goes before such
        a program gets sudo or starts. gridctl refuses both while there is one, whatever happens here."""
        await self.look()
        if self.seen.key is None and not self._setting_up():
            return
        self.sudo_block = True
        sure = await self.cut("sudo")
        self._audit("gpu.sudo_block", {"program": slug, "confirmed": sure})
        if not sure and await self._listens():
            raise GpuError("Use GPU is on, and the GPU part of this computer did not answer when it was told to stop. Turn Use GPU "
                           "off in Settings, wait a moment, and try again.", "gpu_bridge_on")

    async def _listens(self) -> bool:
        try:
            async with asyncio.timeout(2):
                _, writer = await asyncio.open_unix_connection(str(self.link.folder / "link" / "link.sock"))
        except OSError:
            return False
        writer.close()
        return True

    async def sudo_found(self, slug: str) -> None:
        """The VM says that a program has sudo, and nobody told this server before."""
        try:
            await self.before_sudo(slug)
        except GpuError as exc:
            log.warning("a program has sudo while the GPU may be connected: %s", exc.message)

    def _owed(self) -> list[str]:
        owed = serialize.loads(self.db.get_setting("gpu_cancel_owed"), [])
        return [slug for slug in owed if isinstance(slug, str)] if isinstance(owed, list) else []

    async def cancel_all(self, slug: str = "", seconds: float = OFF_SECONDS) -> None:
        """End the jobs of one program, or all. Written down first: what cannot be said now is said at the next contact,
        also after a restart of this server."""
        if self.seen.key is None and not self.db.one(
                "SELECT 1 AS n FROM gpu_jobs WHERE state NOT IN ('done','failed','cancelled','lost') AND (?='' OR program_slug=?) LIMIT 1", (slug, slug)):
            return
        self.db.set_setting("gpu_cancel_owed", serialize.dumps(sorted({*self._owed(), slug})))
        with contextlib.suppress(GpuError):
            await self._pay(seconds)

    async def forget_jobs(self, slug: str) -> None:
        """The program starts over and no longer knows of its jobs."""
        if self.db.one("SELECT 1 AS n FROM gpu_jobs WHERE state NOT IN ('done','failed','cancelled','lost') AND program_slug=? LIMIT 1", (slug,)):
            await self.cancel_all(slug)

    async def _pay(self, seconds: float = ANSWER_SECONDS) -> None:
        async with self._pay_lock:
            for slug in self._owed():
                await self.ask("cancel_all", program=slug, timeout=seconds)
                left = [one for one in self._owed() if one != slug]
                self.db.set_setting("gpu_cancel_owed", serialize.dumps(left) if left else None)

    async def kill(self) -> None:
        """The kill switch. Releasing it starts nothing again."""
        self._stops += 1
        self.expire()
        self._audit("gpu.kill", {})
        await self.cancel_all()

    # -- requests to this computer -------------------------------------------------------------------
    async def _leave(self, verb: str, *words: str) -> str:
        request = secrets.token_hex(8)
        line = hostgpu.make_request(verb, request, *words)
        try:
            await self.ctx.gridctl.run("gpu-request", "put", stdin=line + "\n")
        except GridctlError as exc:
            if "another request is waiting" in str(exc):
                raise GpuError("This computer is still working on the last request. Try again in a moment.", "gpu_busy")
            if "is locked" in str(exc):
                raise GpuError("Use GPU is locked on this computer.", "locked", 403)
            log.warning("a request could not be left: %s", exc)
            raise GpuError("Cybertron could not pass this on to %s. Try again in a moment." % self.here(), "gpu_busy") from None
        self._asked[request] = (verb, {})
        for old in list(self._asked)[:-20]:
            del self._asked[old]
        if self.seen.beside is not None:
            self._spent = self.seen.beside["nonce"]
        return request

    async def _new_nonce(self) -> None:
        """Each one works once, also for "off". After a request the computer needs a moment to publish the next."""
        stops, begun = self._stops, time.monotonic()
        while self.seen.beside is None or self.seen.beside["nonce"] == self._spent:
            if time.monotonic() - begun > NONCE_SECONDS:
                raise GpuError("This computer is still working on the last request. Try again in a moment.", "gpu_busy")
            await asyncio.sleep(0.2)
            await self.look()
            if stops != self._stops:        # whoever turns it off waits for this
                raise GpuError("Use GPU was turned off in the meantime.", "gpu_off")

    async def _request(self, verb: str, *words: str) -> str:
        """Everything but "off": only to a helper that was heard just now, and one thing at a time."""
        if not self._fresh():
            raise GpuError(self._not_heard(), "gpu_unavailable")
        if self._setting_up():
            raise GpuError("This computer is still working on the last request. Try again when it has finished.", "gpu_busy")
        if self.seen.offer is None or verb not in self.seen.offer["verbs"]:
            raise GpuError("The GPU part of this computer cannot do that yet.", "not_available")
        await self._new_nonce()
        request = await self._leave(verb, self.seen.beside["nonce"], *words)
        self._pending, self._failed = (verb, request, time.monotonic()), ""
        self._tell()
        return request

    def _setting_up(self) -> bool:
        progress = self.seen.progress
        return self._pending is not None or (progress is not None and progress["phase"] not in ENDED_PHASES and self._fresh())

    def _why_not_on(self) -> GpuError | None:
        """What is in the way of turning it on, except a setup that is running."""
        if self._is_locked():
            return GpuError("Use GPU is locked on this computer.", "locked", 403)
        if self._kill_on():
            return GpuError("The kill switch is on. Release it first.", "gpu_off")
        if hold := self.ctx.updates.hold():
            return GpuError(hold, "gpu_busy")
        state, reason, _ = self.state()
        if state == "halted":
            return GpuError("Use GPU was stopped for safety. Allow it again first.", "gpu_halted")
        if state == "unavailable":
            return GpuError(reason)
        if self.sudo_programs:
            return GpuError("%s %s sudo, which is full control of the machine the programs run on. Take it away and restart the desktop "
                            "first." % (", ".join(self._names(self.sudo_programs)), "has" if len(self.sudo_programs) == 1 else "have"), "gpu_sudo_block")
        return None

    async def turn_on(self, digest: object) -> None:
        stops = self._stops
        await self._current()
        if problem := self._why_not_on():
            raise problem
        if self.seen.key is not None:
            return
        self._same_offer(digest)
        self._again, self._gave_up = [], False
        await self._ask_on(stops, "user")

    async def _ask_on(self, stops: int, actor: str, **why: str) -> None:
        """Whoever turned it off while this was on its way was later, and wins."""
        async with self._switch_lock:
            if stops == self._stops:
                digest = self.seen.offer_digest
                request = await self._request("on", digest)
                self._audit("gpu.on_requested", {"request": request, "offer": digest, **why}, actor)
            if stops != self._stops:        # the one who turned it off waits for the lock, and takes the request back
                raise GpuError("Use GPU was turned off in the meantime.", "gpu_off")
            self._resumed = True

    def _want(self, on: bool) -> None:
        """Kept apart from whether it is on: only the owner's own "off" ends the wish, here or at the computer itself."""
        for name, value in (("gpu_was_on", "1" if on else None), ("gpu_was_version", self.ctx.updates.version() if on else None)):
            if self.db.get_setting(name) != value:
                self.db.set_setting(name, value)

    def _same_offer(self, digest: object) -> None:
        if self.seen.offer is None or digest != self.seen.offer_digest:
            raise GpuError("What would be installed has changed in the meantime. Look at the list again.", "gpu_offer_changed")

    async def turn_off(self, *, jobs: bool = False) -> None:
        """Works always, and the service ends its jobs with it. ``jobs``: tell it so first, and again at the next contact when it
        has not heard, for whoever wants above all that they end."""
        self._stops += 1
        self._cutting += 1                  # already while the jobs are ended, or one could slip in between
        try:
            self._want(False)
            self._pending, self._resumed, self._gave_up = None, True, False
            self._audit("gpu.mode_off", {"why": "stopped by the user" if jobs else "turned off by the user"}, "user")
            if jobs:
                self.expire()
                await self.cancel_all()
            await self.cut("user")
        finally:
            self._cutting -= 1

    async def pause(self, on: bool) -> None:
        await self.look()
        if not on and self._kill_on():
            raise GpuError("The kill switch is on. Release it first.", "gpu_off")
        await self.ask("pause" if on else "resume")
        self._audit("gpu.paused" if on else "gpu.resumed", {}, "user")
        await self._ask_state()

    async def request(self, verb: str, *words: str, detail: dict | None = None, digest: object = None) -> None:
        """A test, a model, the converter, removing the installation, or allowing it again."""
        await self._current()
        if self._is_locked() and verb not in ("model-remove", "remove-install"):
            raise GpuError("Use GPU is locked on this computer.", "locked", 403)
        if verb == "converter-add":
            self._same_offer(digest)
            words = (self.seen.offer_digest,)
        if verb in ("model-add", "model-remove") and words[0] not in {
                model["name"] for model in (self.seen.offer or {}).get("models", ())}:
            raise GpuError("There is no such model on the list.", "not_available", 404)
        request = await self._request(verb, *words)
        self._asked[request] = (verb, detail or {})
        self._audit(ENTRIES[verb][0], {"request": request, **(detail or {})}, "user")

    async def remove_install(self) -> None:
        await self._current()
        if self.seen.key is not None:
            await self.turn_off()
        await self.request("remove-install")

    async def _after_start(self) -> None:
        """Once after each start of this server, and only when the computer has been heard since: put the GPU files in
        place that came with an upgrade, and turn on again what the owner had on. Also, a few times, when the service went
        away by itself."""
        failed = self._why_off() == "failed"
        if self.seen.heard < self._started or self._setting_up() or (self._resumed and self._update_asked and not failed):
            return
        stops = self._stops
        if not self._update_asked and self._newer_files():      # later again, when the computer is locked or busy now
            digest = await asyncio.to_thread(self._host_files)
            if digest:
                with contextlib.suppress(GpuError):
                    request = await self._request("host-update", digest)
                    self._update_asked = True
                    self._audit("gpu.host_update_requested", {"request": request})
                    return
        if (self._resumed and not failed) or self._gave_up or self.seen.key is not None:
            return
        if self.db.get_setting("gpu_was_on") != "1":
            self._resumed = True
            return
        await self.facts(fresh=True)
        # Something new that would be installed is a new question to the owner.
        if self._why_not_on() is not None or not self.seen.offer["installed"]:
            return                          # as long as this server runs it is tried again
        if failed:
            self._again = [at for at in self._again if time.monotonic() - at < 3600]
            if len(self._again) >= AGAIN_PER_HOUR:
                self._gave_up = True
                self._audit("gpu.gave_up", {})
                return
        upgraded = self.db.get_setting("gpu_was_version") != self.ctx.updates.version()
        with contextlib.suppress(GpuError):     # it is tried again, unless the owner has turned it off
            await self._ask_on(stops, "system", why="again, because it had ended by itself" if failed else
                               "again after the upgrade" if upgraded else "again after a restart")
            if failed:
                self._again.append(time.monotonic())

    def _comes_back(self) -> bool:
        """Will _after_start() turn it on by itself, as soon as nothing is in the way?"""
        ended = self._why_off()
        return (self.db.get_setting("gpu_was_on") == "1" and self.seen.key is None and not self._gave_up
                and not self._setting_up() and not self._is_locked()
                and ended != "owner" and (ended == "failed" or not self._resumed)
                and (self.seen.offer is None or (self.seen.offer["installed"] and self.seen.offer["situation"] != "halted")))

    def _host_files(self) -> str:
        try:
            with open(HOST_FILES, "rb") as handle:
                return hashlib.file_digest(handle, "sha256").hexdigest()
        except OSError:
            return ""

    def _newer_files(self) -> bool:
        """Never older ones: after a rollback the computer keeps what it has."""
        offer = self.seen.offer
        return (offer is not None and "host-update" in offer["verbs"]
                and bool(_older(offer["host_version"], self.ctx.updates.version())))

    # -- what the page shows ---------------------------------------------------------------------------
    def platform(self) -> str:
        if self.simulation is not None:
            return "mac"
        return {"lima": "mac", "wsl": "windows"}.get(self.ctx.updates.platform(), "linux")

    def here(self, first: bool = False) -> str:
        text = "this Mac" if self.platform() == "mac" else "this computer"
        return text[0].upper() + text[1:] if first else text

    def _not_heard(self) -> str:
        if self.platform() == "linux":
            return "Not available on this device. " + OTHER_DEVICES
        return "Cybertron has not heard from %s. Open the Cybertron app there once, then look here again." % self.here()

    def state(self) -> tuple[str, str, str]:
        """(state, reason, help)"""
        if self.seen.key is not None and self.platform() != "linux":
            if self.shake is None and self.shake_problem:
                return "unavailable", self.shake_problem, ""
            if self.shake is None and (not self._key_known or time.monotonic() - self._key_since < LINKED_SECONDS):
                return "setting_up", "", ""
            if not self.linked:
                return "unavailable", "The GPU part of %s does not answer at the moment." % self.here(), (
                    "If this does not end, turn Use GPU off and on again.")
            state = self.shake["state"]
            if state == "on" and any(job["state"] == "running" for job in self.jobs):
                state = "running"
            return state, self.shake["reason"], ""
        if self.platform() == "linux" or not self._fresh():
            return "unavailable", self._not_heard(), ""
        if self.seen.offer is None:
            return "unavailable", self.seen.offer_problem or "%s has not said yet what its GPU can do." % self.here(True), ""
        if self._setting_up():
            return "setting_up", "", ""
        return self._situation(self.seen.offer)

    def _situation(self, offer: dict) -> tuple[str, str, str]:
        here, situation = self.here(), offer["situation"]
        if self.locked or situation == "locked":
            return "off", "Use GPU is locked on %s." % here, "Somebody who administers it has locked this. It cannot be turned on from this page."
        if situation == "halted":
            return "halted", "Use GPU was stopped for safety.", ""
        if situation == "ready" and offer["released"]:
            if offer["device"]["memory_gb"] and not hostgpu.largest_model(offer["device"]["memory_gb"]):
                situation = "too-little-memory"
            else:
                return "off", "Use GPU ended by itself several times, so Cybertron left it off. You can turn it on again." if self._gave_up else "", ""
        return "unavailable", {
            "no-gpu": "Can't train on this Mac's GPU. Training needs a Mac with an Apple chip (M1 or newer)." if self.platform() == "mac"
                      else "Not available on this device. No graphics chip that can be used was found.",
            "too-little-memory": "%s has too little memory to train models." % self.here(True),
            "wrong-gpu": "Not available on this device. Its graphics chip is not supported.",
            "no-driver": "The driver of the graphics chip is missing or too old. Install the newest one, then look here again.",
            "old-system": "The system of %s is too old for this. Update it, then look here again." % here,
            "port": "Another program on %s is in the way. Restart it, then look here again." % here,
        }.get(situation, "Use GPU is not ready for %s yet. It comes with a later version of Cybertron." % here), ""

    def _progress(self) -> dict | None:
        if self._pending is not None:
            return {"phase": "waiting", "done": 0, "total": 0, "failure": "", "message": "", "detail": "", "request": self._pending[0]}
        if self._failed:
            return {"phase": "failed", "done": 0, "total": 0, "failure": "other", "message": self._failed, "detail": "",
                    "request": self._failed_verb}
        progress = self.seen.progress
        if progress is None:
            return None
        return {"phase": progress["phase"], "done": progress["done"], "total": progress["total"], "failure": progress["failure"],
                "message": hostgpu.FAILURES.get(progress["failure"], ""), "detail": progress["detail"], "request": self._verb(progress["request"])}

    def _named(self, job: dict) -> dict:
        row = self.db.one("SELECT name FROM programs WHERE slug=?", (job["program"],)) or self.db.one(
            "SELECT program_name AS name FROM gpu_jobs WHERE job=?", (job["id"],))
        return {**job, "program_name": row["name"] if row else job["program"]}

    def document(self) -> dict:
        state, reason, more = self.state()
        offer, beside = self.seen.offer, self.seen.beside or {}
        device = (self.shake or offer or {}).get("device")
        device = device if device and device.get("name") else None
        memory = device["memory_gb"] if device else 0
        locked = self._is_locked()
        return {
            "state": state, "reason": reason, "help": more, "platform": self.platform(), "locked": locked,
            "can_switch": not locked and state not in ("unavailable", "halted", "setting_up"),
            "preview": bool((self.shake or {}).get("preview") or (offer and offer["backend"] in hostgpu.PREVIEW_BACKENDS)),
            "device": device, "largest_billions": hostgpu.largest_model(memory), "offer": offer, "offer_digest": self.seen.offer_digest,
            "free_gb": beside.get("free_gb"), "memory_in_use_gb": beside.get("memory_in_use_gb"), "progress": self._progress(),
            "checked": self.shake["checked"] if self.shake else None, "jobs": [self._named(job) for job in self.jobs],
            "usage": self.usage or {"gpu_seconds_today": 0, "jobs_today": 0, "workspace_bytes": 0},
            "limits": self.shake["limits"] if self.shake else dict(hostgpu.LIMITS, memory_gb=hostgpu.memory_limit_gb(memory)),
            "guide": hostgpu.guide(device or {}), "sudo_programs": self._names(self.sudo_programs),
            "was_on": self.db.get_setting("gpu_was_on") == "1", "comes_back": self._comes_back(),
            "last_test": serialize.loads(self.db.get_setting("gpu_last_test"), None),
            "tools": hostgpu.usable_tools(self.shake) if self.linked and self.shake["state"] in ("on", "paused") else [],
            # There is still a key, whatever the state says: then it can be turned off.
            "connected": self.seen.key is not None,
            "host_update": self._newer_files() and HOST_FILES.is_file(),
        }

    def _names(self, slugs: list[str]) -> list[str]:
        found = {row["slug"]: row["name"] for row in self.db.q("SELECT slug, name FROM programs")}
        return [found.get(slug) or slug for slug in slugs]

    def summary(self) -> dict:
        """For /api/state: enough to decide what to draw first."""
        return {"available": UI_AVAILABLE, "state": self.state()[0]}

    async def _current(self) -> None:
        await self.look()
        try:
            await self.facts(fresh=True)
        except GridctlError as exc:
            log.warning("the state of the GPU connection is not known: %s", exc)
            raise GpuError("Cybertron could not check whether this is possible now. Try again in a moment.", "gpu_busy") from None

    async def get(self) -> dict:
        await self.look()
        try:
            await self.facts()
        except GridctlError as exc:
            log.warning("the state of the GPU connection is not known: %s", exc)
        return self.document()

    def _tell(self) -> None:
        """Publish when something has changed that the page shows. Free space and memory change all the time."""
        shown = serialize.dumps({key: value for key, value in self.document().items() if key not in ("free_gb", "memory_in_use_gb")})
        if shown != self._shown:
            self._shown = shown
            self.ctx.events.publish("gpu.updated", {})

    def _audit(self, action: str, detail: dict, actor: str = "system") -> None:
        self.ctx.audit.log(actor, action, detail)

    # -- workspace and log -----------------------------------------------------------------------------
    async def workspace(self, program: dict) -> dict:
        """{"models", "datasets", "results"} as this program may use them. By name and time of creation, as owns()."""
        answer, _ = await self.ask("workspace", program=program["slug"], created=program["created_at"])
        return {"models": [m for m in _objects(answer, "models") if _count(int(m.get("bits") or 0)) and isinstance(m.get("billions"), (int, float))],
                "datasets": _objects(answer, "datasets"),
                "results": [{**result, "files": [{"name": file["name"], "bytes": file["bytes"]} for file in result.get("files") or ()
                                                 if isinstance(file, dict) and hostgpu.ID.fullmatch(str(file.get("name"))) and _count(file.get("bytes"))]}
                            for result in _objects(answer, "results")]}

    async def whole_workspace(self) -> dict:
        models, results = {}, []
        if self.linked:
            for row in self.db.q("SELECT slug, name, created_at FROM programs WHERE host_gpu_tools=1 OR slug IN (SELECT program_slug FROM gpu_jobs) ORDER BY position, id"):
                own = await self.workspace(row)
                models |= {model["id"]: model for model in own["models"]}
                results += [{**result, "program": row["slug"], "program_name": row["name"]} for result in own["results"]]
        return {"models": list(models.values()), "results": results}

    async def log_entries(self) -> list[dict]:
        entries = []
        for entry in self.ctx.audit.entries(200, action="gpu"):
            actor = entry["actor"]
            who = {"user": "You", "system": "Cybertron"}.get(actor) or self._names([actor.partition(":")[2]])[0]
            detail = entry["detail"] if isinstance(entry["detail"], dict) else serialize.loads(entry["detail"], {})
            entries.append({"at": entry["at"], "text": log_text(entry["action"], detail if isinstance(detail, dict) else {}), "who": who})
        if self.linked:
            with contextlib.suppress(GpuError):
                answer, _ = await self.ask("audit_tail")
                entries += [{"at": str(one.get("at") or "")[:32], "text": hostgpu.clean_text(one.get("text") or "", 300), "who": self.here(True)}
                            for one in answer.get("entries") or () if isinstance(one, dict)][:200]
        return sorted(entries, key=lambda entry: entry["at"], reverse=True)[:200]


def _objects(answer: dict, name: str) -> list[dict]:
    items = answer.get(name) if isinstance(answer.get(name), list) else []
    return [item for item in items if isinstance(item, dict) and hostgpu.ID.fullmatch(str(item.get("id")))]


_LOG = {
    "gpu.on_requested": "Turning on Use GPU was asked for", "gpu.mode_on": "The GPU was connected", "gpu.mode_off": "Use GPU was turned off",
    "gpu.setup_started": "This computer started to set it up", "gpu.setup_finished": "This computer finished the setup",
    "gpu.setup_failed": "The setup did not work", "gpu.test_requested": "A test was asked for",
    "gpu.test_passed": "The test passed", "gpu.test_failed": "The test did not pass", "gpu.paused": "GPU jobs were paused",
    "gpu.resumed": "GPU jobs go on", "gpu.kill": "The kill switch ended all GPU jobs",
    "gpu.sudo_block": "Use GPU was turned off, because a program gets sudo", "gpu.lock_seen": "Use GPU is locked on this computer",
    "gpu.halt_seen": "Use GPU was stopped for safety", "gpu.gave_up": "Use GPU ended by itself several times and was left off",
    "gpu.clear_halt_requested": "Allowing Use GPU again was asked for", "gpu.halt_cleared": "Use GPU was allowed again",
    "gpu.clear_halt_failed": "Use GPU was not allowed again",
    "gpu.model_add_requested": "Adding a model was asked for", "gpu.model_added": "A model was added", "gpu.model_add_failed": "A model was not added",
    "gpu.model_remove_requested": "Removing a model was asked for", "gpu.model_removed": "A model was removed",
    "gpu.model_remove_failed": "A model was not removed",
    "gpu.converter_requested": "Adding the converter was asked for", "gpu.converter_added": "The converter was added",
    "gpu.converter_failed": "The converter was not added",
    "gpu.remove_requested": "Removing the installed tools was asked for", "gpu.install_removed": "The installed tools were removed",
    "gpu.remove_failed": "The installed tools were not removed",
    "gpu.host_update_requested": "Putting the GPU part of the upgrade in place was asked for",
    "gpu.host_updated": "The GPU part that came with the upgrade was put in place",
    "gpu.host_update_failed": "The GPU part that came with the upgrade was not put in place",
    "gpu.tool_requested": "Asked to use the GPU", "gpu.job_started": "A job was started", "gpu.job_finished": "A job ended",
    "gpu.job_denied": "A job was not allowed", "gpu.job_cancelled": "A job was cancelled",
    "gpu.budget_set": "GPU hours of a unit were set",
    "gpu.dataset_uploaded": "A dataset was copied to this computer", "gpu.result_fetched": "A result was copied to a program",
}


def log_text(action: str, detail: dict) -> str:
    text = _LOG.get(action, action)
    if action == "gpu.on_requested" and detail.get("why"):
        text += ", %s" % detail["why"]
    if action == "gpu.budget_set":
        return "GPU hours of the unit %s: %s" % (detail.get("unit"), "%g in 7 days" % detail["hours"] if detail.get("hours") else "none")
    words = [str(detail[key]) for key in ("name", "job", "state") if detail.get(key)]
    text = "%s (%s)" % (text, ", ".join(words)) if words else text
    if failure := detail.get("failure"):
        text += ". " + {"stopped": "It was stopped.", "untaken": "The computer did not take the request."}.get(
            failure, hostgpu.FAILURES.get(failure, hostgpu.FAILURES["other"]))
    return text
