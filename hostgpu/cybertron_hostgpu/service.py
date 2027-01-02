"""The GPU service: one process that runs while Use GPU is on, and for the length of a test.

It starts closed: its sockets are there, but no key was given to anybody. The launcher tests it and then opens it
(``accept``), which makes the key of this session. From then on the control server can hand in jobs the owner approved.
Nothing that comes over the link can open it, clear a halt, change a limit, install anything or name a path.

    starting   opened, waiting for the control server's first signed hello
    on         ready, or a job is running
    paused     one state for the page, the terminal and the service itself; no job runs and the memory is free
    off        closed; the process ends
    halted     somebody used stop-all; only an explicit "allow it again" ends that

Locking: ``self._lock`` guards everything in here. A backend is never called while it is held, because a backend may
hang; that is also why off and stop-all work from the process groups a job was started with.
"""
from __future__ import annotations

import calendar
import getpass
import hashlib
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Callable

from cybertron_common import hostgpu
from cybertron_common.hostgpu import GB, LIMITS, HostGpuError, clean_text

from . import state
from .audit import AuditLog, Witness, system_log
from .backends import load
from .backends.base import Backend, Handle, Places, owner_key
from .jobqueue import JobBook, time_limit
from .link import LinkServer

SILENCE = 600                   # seconds without the control server (the job pauses) or the helper (off)
IDLE = 60                       # a service that nobody opens or tests ends itself
HELLO = 15                      # seconds for the first hello after Use GPU was turned on
RELINK_HELLO = 120              # after a restart of the programs' machine the server is still starting
STOP_SECONDS = 12               # a backend has 10 s to end a job; then its process group is killed
STUCK_SECONDS = 20              # then the service goes on without the backend's answer
PRESSURE_SECONDS = 30
FREE_GB = 5                     # a job is stopped before the disk runs out
KEEP_SAVES = 7 * 24 * 3600      # what a failed or cancelled job had saved; until then it counts towards the workspace
JOB_MINUTE = 60                 # on top of a job's time limit, in case the backend's own guard fails

NOTIFY = {"job": "A GPU job has started on this Mac."}
OFF_TEXT = {
    "page": "Turned off in Settings.", "terminal": "Turned off in the terminal.",
    "sudo": "Turned off, because a program with sudo is running.", "lock": "Turned off, because Use GPU was locked.",
    "stop": "Turned off, because Cybertron was stopped.", "upgrade": "Turned off for an upgrade.",
    "no-hello": "Turned off, because Cybertron did not connect.",
    "silence": "Turned off, because Cybertron was not heard on this computer for 10 minutes.",
    "link": "Turned off, because the connection to Cybertron was lost.",
    "uninstall": "Turned off, because Cybertron was removed.", "ended": "The GPU service ended.",
    "test": "The test is over.",
}
# Somebody's decision, or a rule: these also end the jobs that wait for the first hello after an upgrade.
ENDS_JOBS = ("page", "terminal", "lock", "stop", "stop-all", "sudo", "uninstall")
OFF_REASON = "Use GPU is off."


class Refused(HostGpuError):
    """A plain sentence, and one word the server can act on."""

    def __init__(self, text: str, code: str = "refused"):
        super().__init__(text)
        self.code = code


def notify(key: str) -> bool:
    """A notification on the Mac, with a fixed text. False when it could not be posted."""
    if sys.platform != "darwin":
        return False
    try:
        done = subprocess.run(
            ["/usr/bin/osascript", "-e", "on run argv", "-e",
             "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run", NOTIFY[key],
             "Cybertron"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def memory_pressure() -> int:
    """1 normal, 2 warn, 4 critical (macOS); 0 when it cannot be read."""
    if sys.platform != "darwin":
        return 0
    try:
        done = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"], timeout=5, check=False,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return int(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def our_group(group: int) -> bool:
    """Whether a process group that was written down earlier is still one of our jobs. Numbers are used again."""
    try:
        done = subprocess.run(["/bin/ps", "-axo", "pgid=,uid=,command="], stdin=subprocess.DEVNULL, timeout=10,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    for line in done.stdout.decode("utf-8", "replace").splitlines():
        words = line.split(None, 2)
        if len(words) == 3 and words[0] == str(group) and words[1] == str(os.getuid()) and "cybertron_hostgpu" in words[2]:
            return True
    return False


def kill_group(group: int) -> None:
    if group > 1 and group != os.getpgrp():
        try:
            os.killpg(group, signal.SIGKILL)
        except OSError:
            pass


def folder_bytes(folder: Path) -> int:
    total = 0
    for root, _, files in os.walk(folder):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


class _Run:
    """The job that runs now."""

    def __init__(self, job: dict, began: float):
        self.job, self.began = job, began
        self.handle: Handle | None = None
        self.group = 0                  # as written to run/groups
        self.want = ""                  # "pause", "cancel" or "fail"
        self.why = ""
        self.since = 0.0
        self.killed = False
        self.over = threading.Event()


class Service:
    def __init__(self, places: Places, backend: Backend, *, now: Callable[[], float] = time.time,
                 witness: Witness = system_log, notifier: Callable[[str], bool] = notify,
                 pressure: Callable[[], int] = memory_pressure, user: str | None = None, ticks: float = 5.0):
        self.places, self.backend, self._now, self._ticks = places, backend, now, ticks
        self._notify, self._pressure = notifier, pressure
        self.user = getpass.getuser() if user is None else user
        for folder in (places.home, places.run, places.workspace, places.models, places.datasets, places.jobs,
                       places.outputs, places.incoming):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.audit = AuditLog(places.home, user=self.user, witness=witness, now=now)
        self._lock = threading.RLock()
        self._wake = threading.Condition(self._lock)
        self.book = JobBook(places.home)
        self.closed = threading.Event()
        self.state, self.reason, self.session, self.by = "off", OFF_REASON, "", ""
        self.paused: dict | None = None
        self._off_started = False
        self._testing = False
        self._run: _Run | None = None
        self._hello_by = 0.0
        self._hello = threading.Event()
        self._heard = self._base = self._last_tick = self._used = now()
        self._pressed_since = self._pressure_at = self._disk_at = 0.0
        self._full = ""
        self._bytes = folder_bytes(places.workspace)
        self._hashes: dict[tuple, str] = {}
        self._found = self._detect()
        self.device = clean_text(self._found.get("name") or "", 80, self.user)
        self._end_leftovers()
        self._take_back_jobs()
        self._tidy()
        self.link = LinkServer(places.run / "link.sock", self._answer, on_hello=self._on_hello, on_heard=self._on_heard,
                               on_refused=lambda text: self.audit.add("link.refused", text))
        # The self-test of the sandbox needs a real key file to fail on. This one opens nothing.
        self._write_key(secrets.token_bytes(32))
        self._save_state()
        self._worker = threading.Thread(target=self._work, name="gpu-jobs", daemon=True)
        self._worker.start()

    # -- start ---------------------------------------------------------------------------------

    def _detect(self) -> dict:
        try:
            return self.backend.detect()
        except Exception as error:          # a backend that cannot even look is one that cannot train
            self._trouble("detect", error)
            return {"name": "", "memory_gb": 0, "gpu_cores": 0, "usable": False, "reason": "Not available on this device."}

    def _trouble(self, where: str, error: BaseException) -> None:
        """An error nobody planned for: its kind and its last line of code go to the record, never to the page."""
        frames = traceback.extract_tb(error.__traceback__)
        place = "%s:%d" % (os.path.basename(frames[-1].filename), frames[-1].lineno) if frames else ""
        self.audit.add("error", "%s: %s: %s (%s)" % (where, type(error).__name__, error, place))

    def _groups_file(self) -> Path:
        return self.places.run / "groups"

    def _end_leftovers(self) -> None:
        """Jobs of a service that crashed. They watch for their parent, so this is the second line."""
        groups = set()
        try:
            groups = {int(line) for line in self._groups_file().read_text().split() if line.isdecimal()}
        except OSError:
            pass
        try:
            groups |= set(self.backend.leftover())
        except Exception as error:
            self._trouble("leftover", error)
        for group in groups:
            if our_group(group):
                kill_group(group)
                self.audit.add("job.leftover", "A job of an earlier run was still there. It was ended.")
        self._groups_file().unlink(missing_ok=True)

    def _take_back_jobs(self) -> None:
        """After an upgrade the approved jobs go on. After a crash or a restart of the Mac they do not.

        They stay marked until the first hello, so that they outlive a first try that fails."""
        mark = self.places.home / state.END_JOBS
        turned_off = mark.exists()
        for job in self.book.jobs:
            if job["state"] in hostgpu.JOB_ENDED:
                continue
            if job.get("keep") and turned_off:
                self._end_job(job, "cancelled", "Use GPU was turned off." + self._saved_note(job))
            elif job.get("keep") and self._approved(job):
                job.update(state="queued", paused_reason="")
            else:
                self._end_job(job, "failed", "The job ended, because this computer or Cybertron stopped while it waited "
                                             "or ran." + self._saved_note(job))
        self.book.save()
        mark.unlink(missing_ok=True)

    def _tidy(self) -> None:
        """Remove the folders of jobs that ended more than seven days ago, and of jobs the book has forgotten."""
        now = self._now()
        with self._lock:
            jobs = {(job["owner"], job["id"]): (job["state"] in hostgpu.JOB_ENDED, job["finished_at"]) for job in self.book.jobs}
        for folder in sorted(self.places.jobs.glob("*/*")):
            try:
                if folder.is_symlink() or folder.parent.is_symlink() or not folder.is_dir():
                    continue
                ended, at = jobs.get((folder.parent.name, folder.name), (True, ""))
                try:
                    since = calendar.timegm(time.strptime(at, "%Y-%m-%dT%H:%M:%SZ"))
                except ValueError:
                    since = folder.stat().st_mtime
                if not ended or now - since <= KEEP_SAVES:
                    continue
                size = folder_bytes(folder)
                shutil.rmtree(folder)
            except OSError as error:
                self._trouble("tidy", error)
                continue
            with self._lock:
                self._bytes = max(0, self._bytes - size)
            if size:                        # a job that is done leaves an empty folder: its result was moved away
                self.audit.add("job.saves_removed", "What an unfinished job had saved was removed after 7 days.",
                               program=folder.parent.name.partition("~")[0], job=folder.name, bytes=size)

    @staticmethod
    def _saved_note(job: dict) -> str:
        return " Its last save is from step %d." % job["finished_steps"] if job["finished_steps"] else ""

    def _approved(self, job: dict) -> bool:
        """The stored job is still exactly what the owner approved, on this device."""
        return job["digest"] == hostgpu.params_digest(job["tool"], job["arguments"], job["program"], job["created"],
                                                      self.backend.name, self.device)

    # -- what it says about itself ---------------------------------------------------------------

    def _write_key(self, key: bytes | None) -> None:
        path = self.places.run / "key"
        path.unlink(missing_ok=True)
        if key:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as file:
                file.write(key.hex())

    def _save_state(self) -> None:
        run = self._run
        state.write_json(self.places.home / state.STATE, {
            "state": self.state, "reason": self.reason, "since": state.stamp(self._now()), "session": self.session,
            "by": self.by, "job": run.job["id"] if run else "", "program": run.job["program"] if run else "",
            "paused_by": self.paused["by"] if self.paused else "", "paused_why": self.paused["why"] if self.paused else ""})

    def checked(self) -> dict | None:
        """The last preflight, when it was for the system and the packages of now."""
        data = state.read_json(self.places.checked, {})
        if not data:
            return None
        return dict(data, passed=bool(data.get("passed")) and data.get("fingerprint") == self.backend.fingerprint())

    def handshake(self) -> dict:
        with self._lock:
            word = self.state if self.state in hostgpu.STATES else "off"
            reason = self.reason or OFF_REASON
        return hostgpu.handshake(
            state=word, reason=clean_text(reason, 500, self.user), backend=self.backend.name,
            device=dict(self._found, name=self.device), capabilities=self.backend.capabilities(),
            tools=[name for name in self.backend.tools() if name in hostgpu.TOOLS] + list(hostgpu.FREE_TOOLS),
            checked=self.checked(), packages=self.backend.packages(), session=self.session or "closed")

    def usage(self) -> dict:
        with self._lock:
            return {"gpu_seconds_today": int(self._seconds_today()), "jobs_today": self.book.jobs_today(self._now()),
                    "workspace_bytes": self._bytes}

    def _seconds_today(self) -> float:
        now = self._now()
        return self.book.seconds_today(now) + (max(0.0, now - self._run.began) if self._run else 0.0)

    def _clean_job(self, job: dict) -> dict:
        out = self.book.public(job)
        out["error"] = clean_text(out["error"], 1000, self.user)
        out["paused_reason"] = clean_text(out["paused_reason"], 300, self.user)
        out["metrics"] = self._clean_metrics(out["metrics"])
        return out

    def _clean_metrics(self, metrics: object) -> dict:
        out = {}
        for key, value in list(metrics.items())[:40] if isinstance(metrics, dict) else ():
            if isinstance(value, str):
                value = clean_text(value, 200, self.user)
            elif isinstance(value, float) and not abs(value) < float("inf"):
                value = None                # NaN and infinity are not JSON; the text says what happened
            elif not isinstance(value, (bool, int, float, type(None))):
                continue
            out[clean_text(key, 40)] = value
        return out

    # -- on, off ---------------------------------------------------------------------------------

    def accept(self, who: str, seconds: float = HELLO) -> bytes:
        """Open the service for the programs: a new session and a new key. Again: a new key for the same session."""
        with self._lock:
            if state.halted(self.places.home):
                raise Refused(hostgpu.FAILURES["halted"], "halted")
            if self._off_started or self.closed.is_set():
                raise Refused(OFF_REASON, "off")
            if not (self.checked() or {}).get("passed"):
                raise Refused("The test of this computer has to pass first.", "test")
            if self._testing:
                raise Refused("The test is still running.", "busy")
            again = self.state in ("on", "paused")
            key = secrets.token_bytes(32)
            if not again:
                self.session = "s-" + secrets.token_hex(8)
                self.state, self.reason = "starting", "Use GPU is starting."
            self._hello.clear()
            self._hello_by = self._now() + seconds
            self._heard = self._base = self._now()
            self._write_key(key)
            self._save_state()
            self.link.open(key)
        self.audit.add("link.again" if again else "on", "The connection was made again." if again else "Turned on.", who,
                       witness=not again)
        return key

    def wait_hello(self, seconds: float) -> bool:
        return self._hello.wait(seconds)

    def _on_hello(self) -> None:
        with self._wake:
            self._heard = self._now()
            self._hello_by = 0.0
            if self.state == "starting":
                self.state, self.reason = ("paused", self.paused["why"]) if self.paused else ("on", "")
                self._save_state()
                for job in self.book.jobs:
                    job.pop("keep", None)
                self.book.save()
            self._hello.set()
            self._wake.notify_all()

    def _on_heard(self) -> None:
        with self._lock:
            self._heard = self._now()

    def off(self, who: str, *, keep_jobs: bool = False, halted: bool = False) -> None:
        """End everything. The key dies first, then the jobs. Comes back when it is done; safe to call twice."""
        with self._wake:
            first, self._off_started = not self._off_started, True
            if first:
                was, self.state, self.by = self.state, "halted" if halted else "off", who
                self.reason = hostgpu.FAILURES["halted"] if halted else OFF_TEXT.get(who, OFF_REASON)
                self.link.forget()
                self._write_key(None)
                run = self._run
                if run:
                    self._end_run(run, "pause" if keep_jobs else "cancel", "Use GPU was turned off for an upgrade."
                                  if keep_jobs else "Use GPU was turned off.")
                for job in self.book.jobs:
                    if job["state"] in ("queued", "paused"):
                        if keep_jobs or job.get("keep") and who not in ENDS_JOBS and not halted:
                            # one the owner paused stays approved, and goes on with the others
                            job.update(state="paused", paused_reason="Use GPU was turned off for an upgrade.", keep=True)
                        else:
                            self._end_job(job, "cancelled", "Use GPU was turned off.")
                self.book.save()
                self._save_state()
                self._wake.notify_all()
        if not first:
            self.closed.wait(STUCK_SECONDS + 5)
            return
        if run:
            run.over.wait(5 if halted else STOP_SECONDS)
            if not run.over.is_set():
                self._kill(run)
                run.over.wait(3)
            with self._lock:
                if not run.over.is_set():
                    self._settle(run, None)     # the backend hangs; its processes are gone
                if keep_jobs and run.job["state"] == "paused":
                    run.job["keep"] = True
                self.book.save()
        self.link.close()
        with self._lock:
            self._save_state()
        if was != "off" or halted:
            self.audit.add("halted" if halted else "off", "Everything was stopped." if halted else self.reason, who,
                           witness=True)
        self.closed.set()

    def stop_all(self, who: str) -> None:
        """The mark comes first: whatever hangs from here on, nothing starts again."""
        state.halt(self.places.home)
        self.off(who, halted=True)

    # -- pause -----------------------------------------------------------------------------------

    def pause(self, by: str, why: str) -> None:
        with self._wake:
            if self.state not in ("on", "paused", "starting"):
                raise Refused(OFF_REASON, "off")
            if self.paused and "auto" in (by, self.paused["by"]) and not (by != "auto" and self.paused["by"] == "auto"):
                return                      # what a person paused keeps that person's reason
            self.paused = {"by": by, "why": why, "at": state.stamp(self._now())}
            if self.state == "on":
                self.state = "paused"
            self.reason = why if self.state == "paused" else self.reason
            if self._run:
                self._end_run(self._run, "pause", why)
            self._save_state()
        self.audit.add("pause", why, by)

    def resume(self, by: str) -> None:
        """Jobs the host holds as paused go on, each with the approval it has. Nothing new can start from here."""
        with self._wake:
            if state.halted(self.places.home):
                raise Refused(hostgpu.FAILURES["halted"], "halted")
            if self.state not in ("on", "paused"):
                raise Refused(OFF_REASON, "off")
            if not self.paused:
                return
            self.paused = None
            self.state, self.reason = "on", ""
            first = min((job["order"] for job in self.book.waiting()), default=self._now())
            for job in self.book.jobs:
                if job["state"] == "paused":
                    first -= 1
                    job.update(state="queued", paused_reason="", order=first)
            self.book.save()
            self._save_state()
            self._wake.notify_all()
        self.audit.add("resume", "Jobs can run again.", by)

    # -- the test --------------------------------------------------------------------------------

    def test(self, progress: Callable[[int, int, str], None]) -> dict:
        """The preflight. The record of the GPU part is its last step; the rest is the backend's."""
        with self._lock:
            if self._testing or self._run:
                raise Refused("A GPU job is running. Try again when it is done.", "busy")
            if self._off_started:
                raise Refused(OFF_REASON, "off")
            self._testing = True
        began = self._now()
        try:
            try:
                result = self.backend.preflight(progress)
                steps = [{"name": str(step["name"])[:40], "ok": bool(step["ok"]),
                          "text": clean_text(step["text"], 500, self.user),
                          "detail": clean_text(step.get("detail") or "", 1000, self.user)} for step in result["steps"]]
                passed, failure = bool(result["passed"]), str(result.get("failure") or "")
                spent = float(result.get("gpu_seconds") or 0)
            except HostGpuError as error:
                steps, passed, failure, spent = [{"name": "test", "ok": False, "text": clean_text(str(error), 500, self.user),
                                                  "detail": ""}], False, "test", self._now() - began
            except Exception as error:
                self._trouble("preflight", error)
                steps, passed, failure, spent = [{"name": "test", "ok": False, "text": hostgpu.FAILURES["test"],
                                                  "detail": type(error).__name__}], False, "test", self._now() - began
            if passed:
                verdict = self.audit.verify()
                passed = verdict["ok"]
                failure = "" if passed else "other"
                steps.append({"name": "record", "ok": passed, "detail": verdict["text"],
                              "text": "The record of GPU activity on this Mac is complete." if passed else
                              "The record of GPU activity on this Mac does not add up: a line in it was changed or "
                              "removed. Use GPU stays off until somebody has looked at it."})
            out = {"passed": passed, "at": state.stamp(self._now()), "fingerprint": self.backend.fingerprint(),
                   "failure": "" if passed else failure if failure in hostgpu.FAILURES else "test", "steps": steps}
            state.write_json(self.places.checked, out)
        finally:
            with self._wake:
                self._testing, self._used = False, self._now()
                self._wake.notify_all()
        with self._lock:
            self.book.spend(spent, self._now())
            self.book.save()
        bad = next((number for number, step in enumerate(steps, 1) if not step["ok"]), 0)
        self.audit.add("test", "This Mac can run GPU jobs." if passed else
                       "The test failed at step %d of %d. %s %s" % (bad, len(steps), steps[bad - 1]["text"],
                                                                     steps[bad - 1]["detail"]))
        return out

    def ready(self, progress: Callable[[int, int, str], None]) -> dict:
        """Before it is opened: a passed preflight for the system of now, and the sandbox's own test every time."""
        found = self.checked()
        if not found or not found.get("passed"):
            return self.test(progress)
        text = self._self_test()
        if text:
            self.audit.add("selftest.failed", text)
            return {"passed": False, "failure": "sandbox", "steps": [{"name": "sandbox", "ok": False, "text": text,
                                                                      "detail": ""}]}
        return found

    def _self_test(self) -> str:
        try:
            return clean_text(self.backend.self_test() or "", 500, self.user)
        except Exception as error:          # a test that cannot run has not passed
            self._trouble("selftest", error)
            return hostgpu.FAILURES["sandbox"]

    # -- jobs ------------------------------------------------------------------------------------

    def _check_open(self) -> None:
        if state.halted(self.places.home):
            raise Refused(hostgpu.FAILURES["halted"], "halted")
        if self.state not in ("on", "paused"):
            raise Refused(OFF_REASON, "off")

    def _check_approval(self, tool: str, arguments: dict, fields: dict) -> None:
        """Computed again from what arrived. A page or a server that changed a number after the yes fails here."""
        expected = hostgpu.params_digest(tool, arguments, fields["program"], fields["created"], self.backend.name,
                                         self.device)
        if not hostgpu.same(fields["digest"], expected):
            self.audit.add("approval.refused", "Something arrived that is not what was approved. It was refused.",
                           program=fields["program"], tool=tool, approval=fields["approval"])
            raise Refused("This is not what was approved. Ask again.", "digest")

    def submit(self, fields: dict) -> dict:
        tool = fields["tool"]
        if tool not in hostgpu.QUEUED_TOOLS or tool not in self.backend.tools():
            raise Refused("This GPU tool does not work on this computer.", "unsupported")
        arguments = hostgpu.check_arguments(tool, fields["arguments"])
        if arguments != fields["arguments"]:
            raise Refused("The arguments of the job are not complete.", "arguments")
        self._check_approval(tool, arguments, fields)
        owner = owner_key(fields["program"], fields["created"])
        with self._lock:
            self._check_open()
            known = self.book.by_approval(fields["approval"])
            if known:                       # the answer to the same message was lost on the way
                if known["digest"] == fields["digest"]:
                    return known
                raise Refused("This approval was used already.", "used")
            if fields["approval"] in self.book.used:
                raise Refused("This approval was used already.", "used")
            self._check_room()
            self._check_name(tool, owner, arguments)
        # The backend looks at files, so not under the lock.
        self._backend_call("check", self.backend.check, self._job_for_backend({
            "id": "", "owner": owner, "tool": tool, "arguments": arguments, "seconds": 0, "finished_steps": 0}))
        with self._wake:
            self._check_open()
            self._check_room()
            self._check_name(tool, owner, arguments)
            if self.book.by_approval(fields["approval"]):
                raise Refused("This approval was used already.", "used")
            job = self.book.add(program=fields["program"], created=fields["created"], owner=owner, tool=tool,
                                arguments=arguments, approval=fields["approval"], digest=fields["digest"],
                                now=self._now())
            self.book.save()
            self._wake.notify_all()
        self.audit.add("job.queued", "A job was handed in.", "program", program=job["program"], job=job["id"], tool=tool,
                       approval=job["approval"], digest=job["digest"])
        return job

    def _check_name(self, tool: str, owner: str, arguments: dict) -> None:
        """The backend knows the results there are; this is about those that are still to come."""
        name, ollama = arguments.get("name"), tool == "gpu_ollama_add"     # names there are for all programs
        if name and any(job["name"] == name and (job["tool"] == "gpu_ollama_add") == ollama and
                        (ollama or job["owner"] == owner) and job["state"] not in hostgpu.JOB_ENDED
                        for job in self.book.jobs):
            raise Refused("Another job that has not ended yet makes \"%s\". Choose another name." % name, "name")

    def _check_room(self) -> None:
        now = self._now()
        active = [job for job in self.book.jobs if job["state"] in ("queued", "running", "paused")]
        # One may run (or be paused in its place) and three may wait.
        if len(active) >= LIMITS["jobs_running"] + LIMITS["jobs_queued"]:
            raise Refused("There are already %d GPU jobs waiting. Try again when one is done." % LIMITS["jobs_queued"],
                          "full")
        if self.book.jobs_today(now) >= LIMITS["jobs_per_day"]:
            raise Refused("There were %d GPU jobs in the last 24 hours. Try again later." % LIMITS["jobs_per_day"], "limit")
        if self._seconds_today() >= LIMITS["gpu_hours_per_day"] * 3600:
            raise Refused("The GPU worked %d hours in the last 24 hours, which is the limit. Try again later."
                          % LIMITS["gpu_hours_per_day"], "limit")
        self._check_disk()

    def _check_disk(self, more: int = 0) -> None:
        if self._bytes + more > LIMITS["workspace_gb"] * GB:
            raise Refused("The folder for GPU jobs is full (%d GB). Remove results or models first."
                          % LIMITS["workspace_gb"], "disk")
        if shutil.disk_usage(self.places.workspace).free < FREE_GB * GB + more:
            raise Refused(hostgpu.FAILURES["disk"], "disk")

    def _backend_call(self, where: str, call: Callable, *args):
        try:
            return call(*args)
        except HostGpuError as error:
            if isinstance(error, Refused):
                raise
            raise Refused(clean_text(str(error), 500, self.user), "backend") from None
        except Exception as error:
            self._trouble(where, error)
            raise Refused(hostgpu.FAILURES["other"], "other") from None

    def _job_for_backend(self, job: dict) -> dict:
        return {"id": job["id"], "owner": job["owner"], "tool": job["tool"], "arguments": dict(job["arguments"]),
                "resume": job["seconds"] > 0, "finished_steps": job["finished_steps"],
                "memory_gb": hostgpu.memory_limit_gb(int(self._found.get("memory_gb") or 0)),
                "seconds": max(1, int(time_limit(job["tool"]) - job["seconds"]))}

    def cancel(self, job: dict, who: str) -> None:
        with self._wake:
            if job["state"] in hostgpu.JOB_ENDED:
                return
            if self._run and self._run.job is job:
                self._end_run(self._run, "cancel", "Cancelled.")
            else:
                self._end_job(job, "cancelled", "Cancelled.")
                self.book.save()
        self.audit.add("job.cancel", "A job is cancelled.", who, program=job["program"], job=job["id"])

    def _end_job(self, job: dict, word: str, error: str) -> None:
        job.update(state=word, error=error, finished_at=state.stamp(self._now()), minutes_left=None, paused_reason="")
        job.pop("keep", None)

    # The one worker. It may be left behind when a backend hangs; then a new one takes its place.

    def _work(self) -> None:
        me = threading.current_thread()
        while not self.closed.is_set():
            with self._wake:
                if self._worker is not me:
                    return
                job = self._next()
                if job is None:
                    self._wake.wait(1.0)
                    continue
                run = self._run = _Run(job, self._now())
                job.update(state="running", started_at=job["started_at"] or state.stamp(self._now()), paused_reason="",
                           resumed_from=job["finished_steps"] if job["seconds"] > 0 else None)
                self.book.save()
                self._save_state()
            self._do(run)

    def _next(self) -> dict | None:
        if self.state != "on" or self.paused or self._testing or self._run or self._off_started:
            return None
        if state.halted(self.places.home) or self._seconds_today() >= LIMITS["gpu_hours_per_day"] * 3600:
            return None
        waiting = self.book.waiting()
        return waiting[0] if waiting else None

    def _do(self, run: _Run) -> None:
        job, outcome = run.job, None
        try:
            if not self._approved(job):
                raise Refused("The stored job is not what was approved, so it was not started.", "digest")
            trouble = self._self_test()
            if trouble:
                self.audit.add("selftest.failed", trouble)
                raise Refused(trouble, "sandbox")
            folder = self.places.jobs / job["owner"] / job["id"]
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self._lock:
                if run.want or self._run is not run:
                    outcome = {"state": "cancelled"}
            if outcome is None:
                handle = self.backend.start(self._job_for_backend(job), folder, lambda data: self._progress(run, data))
                with self._lock:
                    run.handle = handle
                    want = run.want
                self._note_group(run)
                if want:                    # a pause or an off came while it was starting
                    self._tell_backend(run)
                again = run.job["resumed_from"] is not None
                self.audit.add("job.resumed" if again else "job.started",
                               "A job goes on from step %d." % job["finished_steps"] if again else "A job has started.",
                               program=job["program"], job=job["id"], tool=job["tool"], digest=job["digest"])
                if not again and not self._notify("job"):
                    self.audit.add("notify.failed", "This Mac did not show the notification: " + NOTIFY["job"])
                while outcome is None and not run.over.is_set():
                    outcome = handle.wait(0.5)
                    self._note_group(run)   # a backend may prepare for a while before the processes are there
        except HostGpuError as error:
            outcome = {"state": "failed", "error": str(error)}
        except Exception as error:
            self._trouble("job", error)
            outcome = {"state": "failed", "error": hostgpu.FAILURES["other"]}
        with self._wake:
            if not run.over.is_set():
                self._settle(run, outcome)

    def _note_group(self, run: _Run) -> None:
        """In run/, never in the job's own folder: whoever has to end a job without us finds it there."""
        group = run.handle.group if run.handle else 0
        if group > 1 and group != run.group:
            with self._lock:
                if not run.over.is_set():
                    run.group = group
                    self._groups_file().write_text("%d\n" % group)

    def _progress(self, run: _Run, data: dict) -> None:
        with self._lock:
            if run.over.is_set() or not isinstance(data, dict):
                return
            for key in ("step", "steps", "minutes_left"):
                value = data.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 10 ** 9:
                    run.job[key] = int(value)
            if isinstance(data.get("metrics"), dict):
                run.job["metrics"] = self._clean_metrics({**run.job["metrics"], **data["metrics"]})

    def _end_run(self, run: _Run, want: str, why: str) -> None:
        """Ask the backend, in a thread of its own: it may hang. A cancel wins over a pause."""
        if run.over.is_set() or run.want in ("cancel", want) or run.want == "fail" and want == "pause":
            return
        run.want, run.why = want, why
        run.since = run.since or self._now()
        if run.handle:
            self._tell_backend(run)

    def _tell_backend(self, run: _Run) -> None:
        call = run.handle.pause if run.want == "pause" else run.handle.stop

        def ask() -> None:
            try:
                call()
            except Exception as error:
                self._trouble("stop", error)
                self._kill(run)

        threading.Thread(target=ask, name="gpu-stop", daemon=True).start()

    def _kill(self, run: _Run) -> None:
        if not run.killed:
            run.killed = True
            group = (run.handle.group if run.handle else 0) or run.group
            if group > 1:
                kill_group(group)
                self.audit.add("job.killed", "A job did not end in time. Its processes were ended.", job=run.job["id"])

    def _settle(self, run: _Run, outcome: dict | None) -> None:
        """What became of the run. ``outcome`` None: the backend did not answer."""
        job, outcome = run.job, outcome if isinstance(outcome, dict) else {}
        spent = max(0.0, self._now() - run.began)
        job["seconds"] = round(job["seconds"] + max(spent, 0.1), 1)
        self.book.spend(spent, self._now())
        steps = outcome.get("finished_steps")
        if isinstance(steps, int) and not isinstance(steps, bool) and 0 <= steps <= 10 ** 6:
            job["finished_steps"] = steps
        if outcome.get("metrics"):
            job["metrics"] = self._clean_metrics({**job["metrics"], **outcome["metrics"]})
        word = outcome.get("state")
        error = clean_text(outcome.get("error") or "", 1000, self.user)
        if word == "done":                  # also when it finished in the moment somebody paused it
            self._end_job(job, "done", "")
            job["step"] = job["steps"]
        elif run.want == "pause" or word == "paused" and not run.want:
            job.update(state="paused", paused_reason=run.why or "Paused.", minutes_left=None, step=job["finished_steps"])
        elif run.want == "cancel" or word == "cancelled" and not run.want:
            self._end_job(job, "cancelled", run.why or "Cancelled.")
        else:
            self._end_job(job, "failed", run.why or error or hostgpu.FAILURES["other"])
        self._run = None
        self._groups_file().unlink(missing_ok=True)
        run.over.set()
        self.book.save()
        if not self._off_started:
            self._save_state()
        peak = job["metrics"].get("peak_memory_gb")
        self.audit.add("job." + job["state"], job["error"] or job["paused_reason"] or "A job is done.", witness=True,
                       program=job["program"], job=job["id"], seconds=int(job["seconds"]),
                       **({"peak_memory_gb": peak} if peak is not None else {}))
        self._wake.notify_all()

    # -- the clock -------------------------------------------------------------------------------

    def run_clock(self) -> None:
        while not self.closed.wait(self._ticks):
            try:
                self.tick()
            except Exception as error:
                self._trouble("tick", error)

    def tick(self) -> None:
        now = self._now()
        with self._lock:
            jump, self._last_tick = now - self._last_tick, now
            run, word = self._run, self.state
            if jump > max(60.0, 6 * self._ticks) or jump < 0:
                # The Mac slept (or its clock was set): that time was nobody's silence.
                self._base = self._used = now
                if self._hello_by:
                    self._hello_by = now + HELLO
                if run:                     # nor did the job work, so it does not count towards its limit
                    run.began = min(now, run.began + jump)
                    if run.since:
                        run.since = min(now, run.since + jump)
            slept = jump > max(60.0, 6 * self._ticks)
            late = bool(self._hello_by) and now > self._hello_by
            server = now - max(self._heard, self._base)
            helper = now - max(state.helper_heard(self.places.home), self._base)
            idle = word == "off" and not (self._testing or self._off_started) and now - self._used > IDLE
        if state.halted(self.places.home) and not self._off_started:
            self.off("terminal", halted=True)
            return
        if idle:                            # turned off in the moment it was starting: nobody will open it
            self.off("idle")
            return
        if word not in ("starting", "on", "paused"):
            return
        if state.locked_by_administrator():
            self.off("lock")
            return
        if late:
            self.off("no-hello")
            return
        if helper > SILENCE:                # without it nobody watches, whatever the server says
            self.off("silence")
            return
        if run:
            self._watch(run, now, slept, server)
        if now - self._disk_at >= 60:
            self._disk_at = now
            self._tidy()
            size = folder_bytes(self.places.workspace)
            with self._lock:
                self._bytes = size
                if self._run:
                    try:
                        self._check_disk()
                    except Refused as error:
                        self._end_run(self._run, "fail", str(error))

    def _watch(self, run: _Run, now: float, slept: bool, server: float) -> None:
        job = run.job
        if slept:
            self.pause("auto", "This Mac was asleep.")
        elif server > SILENCE:
            self.pause("auto", "Cybertron's server did not answer for 10 minutes.")
        elif self._seconds_today() >= LIMITS["gpu_hours_per_day"] * 3600:
            self.pause("auto", "The GPU worked %d hours in the last 24 hours, which is the limit."
                       % LIMITS["gpu_hours_per_day"])
        elif now - self._pressure_at >= 15:
            self._pressure_at = now
            if self._pressure() < 2:
                self._pressed_since = 0.0
            elif not self._pressed_since:
                self._pressed_since = now
            elif now - self._pressed_since >= PRESSURE_SECONDS:
                self._pressed_since = 0.0
                self.pause("auto", "This Mac is short of memory.")
        with self._wake:
            if run.over.is_set():
                return
            if now - run.began + job["seconds"] > time_limit(job["tool"]) + JOB_MINUTE:
                self._end_run(run, "fail", "Stopped: the job took longer than it is allowed (%d hours)."
                              % (time_limit(job["tool"]) // 3600))
            if run.want and now - run.since > STOP_SECONDS:
                self._kill(run)
            if run.want and now - run.since > STUCK_SECONDS:
                self.audit.add("job.stuck", "A job did not report its end. The service goes on without it.", job=job["id"])
                self._settle(run, None)
                self._worker = threading.Thread(target=self._work, name="gpu-jobs", daemon=True)
                self._worker.start()

    # -- the link --------------------------------------------------------------------------------

    def _answer(self, verb: str, fields: dict, body: bytes) -> tuple[dict, bytes, Callable[[], None] | None]:
        then = None
        try:
            if body and verb != "put_dataset":
                raise Refused("The GPU part does not know this message.", "unknown")
            content, out = getattr(self, "_say_" + verb)(fields, body)
            if verb == "off":
                # Answered first: that is the last message signed with this key.
                then = lambda: threading.Thread(target=self.off, args=("page",), name="gpu-off").start()
            return {"ok": True, **content}, out, then
        except HostGpuError as error:
            return {"ok": False, "error": clean_text(str(error), 1000, self.user), "code": getattr(error, "code", "refused")
                    }, b"", None
        except Exception as error:
            self._trouble("link", error)
            return {"ok": False, "error": hostgpu.FAILURES["other"], "code": "other"}, b"", None

    def _say_state(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        with self._lock:
            return self._fit({"handshake": self.handshake(), "usage": self.usage(), "jobs": self._jobs()}, "jobs"), b""

    def _jobs(self) -> list[dict]:
        """Newest last; those that have not ended always fit, because there are four at most."""
        ended = [job for job in self.book.jobs if job["state"] in hostgpu.JOB_ENDED]
        active = [job for job in self.book.jobs if job["state"] not in hostgpu.JOB_ENDED]
        return [self._clean_job(job) for job in ended[-60:] + active]

    @staticmethod
    def _fit(content: dict, *lists: str) -> dict:
        """An answer is one line of at most HEAD_BYTES: the oldest entries of the longest list go first."""
        while len(hostgpu.canonical(content)) > hostgpu.HEAD_BYTES - 1024:
            longest = max(lists, key=lambda name: len(content[name]))
            if not content[longest]:
                break
            del content[longest][:max(1, len(content[longest]) // 10)]
        return content

    def _say_jobs(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        with self._lock:
            return self._fit({"jobs": self._jobs()}, "jobs"), b""

    def _find(self, fields: dict) -> dict:
        job = self.book.find(fields["job"], fields["program"])
        if job is None:
            raise Refused("There is no such job.", "missing")
        return job

    def _say_job(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        with self._lock:
            return {"job": self._clean_job(self._find(fields))}, b""

    def _say_cancel(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        job = self._find(fields)
        self.cancel(job, "page")
        with self._lock:
            return {"job": self._clean_job(job)}, b""

    def _say_cancel_all(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        with self._lock:
            jobs = [job for job in self.book.jobs if job["state"] not in hostgpu.JOB_ENDED
                    and fields["program"] in ("", job["program"])]
        for job in jobs:
            self.cancel(job, "page")
        return {"cancelled": len(jobs)}, b""

    def _say_submit(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        job = self.submit(fields)
        with self._lock:
            return {"job": self._clean_job(job)}, b""

    def _say_pause(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        self.pause("page", "Paused in Settings.")
        return {}, b""

    def _say_resume(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        self.resume("page")
        return {}, b""

    def _say_off(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        return {}, b""

    def _say_audit_tail(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        self.audit.take_waiting()
        return self._fit({"entries": self.audit.tail(100)}, "entries"), b""

    def _say_workspace(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        owner = owner_key(fields["program"], fields["created"])
        content = {"models": self._rows("models", owner, ("id", "title", "billions", "bits", "fused")),
                   "datasets": self._rows("datasets", owner, ("id", "lines", "bytes")),
                   "results": self._rows("results", owner, ("id", "kind", "model", "files"))}
        return self._fit(content, "results", "datasets", "models"), b""

    def _rows(self, what: str, owner: str, keys: tuple) -> list[dict]:
        rows = []
        for row in self._backend_call(what, getattr(self.backend, what), owner):
            row = {key: row.get(key) for key in keys}
            if "title" in row:
                row["title"] = clean_text(row["title"] or "", 80)
            if "files" in row:
                row["files"] = [{"name": file["name"], "bytes": file["bytes"]} for file in row["files"] or []]
            rows.append(row)
        return rows

    def _say_put_dataset(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        """In pieces. The approval covers the name, the size and the fingerprint of the whole file."""
        content = {"size": fields["size"], "sha256": fields["sha256"]}
        arguments = hostgpu.host_arguments("gpu_dataset_upload", {"name": fields["name"]}, content)
        if "gpu_dataset_upload" not in self.backend.tools():
            raise Refused("This GPU tool does not work on this computer.", "unsupported")
        self._check_approval("gpu_dataset_upload", arguments, fields)
        size, offset, approval = fields["size"], fields["offset"], fields["approval"]
        if not 0 < size <= LIMITS["dataset_mb"] * hostgpu.MB:
            raise Refused("A dataset can have at most %d MB." % LIMITS["dataset_mb"], "limit")
        owner = owner_key(fields["program"], fields["created"])
        with self._lock:
            self._check_open()
            self._check_disk(size)
            if self.book.by_approval(approval) or self.book.used.get(approval, fields["digest"]) != fields["digest"]:
                raise Refused("This approval was used already.", "used")
            done = approval in self.book.used
        if done:                            # the last answer was lost on the way
            known = [row for row in self._rows("datasets", owner, ("id", "lines", "bytes")) if row["id"] == fields["name"]]
            if known:
                return {"next": size, "dataset": known[0]}, b""
            raise Refused("This approval was used already.", "used")
        part = self.places.incoming / (hostgpu.sha256(("%s %s" % (owner, approval)).encode()) + ".part")
        have = part.stat().st_size if part.exists() and offset else 0
        if offset != have:
            return {"next": have}, b""      # go on from here
        if not body or offset + len(body) > size:
            raise Refused("The dataset is not as long as it was said to be.", "size")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | (0 if offset else os.O_TRUNC)
                     | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as file:
            file.write(body)
        if offset + len(body) < size:
            return {"next": offset + len(body)}, b""
        try:
            if self._hash(part) != fields["sha256"]:
                raise Refused("The dataset did not arrive as it was approved.", "digest")
            row = self._backend_call("import", self.backend.import_dataset, part, fields["name"], owner)
        finally:
            part.unlink(missing_ok=True)
        with self._lock:
            self.book.used[approval] = fields["digest"]
            self.book.save()
        self.audit.add("dataset.added", "A dataset was copied to this Mac.", "program", program=fields["program"],
                       dataset=fields["name"], bytes=size, sha256=fields["sha256"], approval=approval)
        return {"next": size, "dataset": {key: row.get(key) for key in ("id", "lines", "bytes")}}, b""

    def _say_get_artifact(self, fields: dict, body: bytes) -> tuple[dict, bytes]:
        arguments = hostgpu.host_arguments("gpu_artifact_fetch", {"artifact": fields["artifact"], "file": fields["file"]})
        self._check_approval("gpu_artifact_fetch", arguments, fields)
        with self._lock:
            self._check_open()
            if self.book.by_approval(fields["approval"]):
                raise Refused("This approval was used already.", "used")
        owner = owner_key(fields["program"], fields["created"])
        path = self._backend_call("artifact", self.backend.artifact, owner, fields["artifact"], fields["file"])
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as file:
            about = os.fstat(fd)
            if about.st_size > LIMITS["fetch_gb"] * GB:
                raise Refused("The file is larger than %d GB, so it cannot be copied." % LIMITS["fetch_gb"], "limit")
            if fields["offset"] > about.st_size:
                raise Refused("The file ended earlier.", "size")
            key = (str(path), about.st_size, about.st_mtime_ns)
            known = self._hashes.get(key)
            if known is None:
                known = self._hash(path)
                self._hashes = {key: known}
            file.seek(fields["offset"])
            piece = file.read(hostgpu.CHUNK)
        if fields["offset"] == 0:
            self.audit.add("artifact.fetched", "A result was copied to a program.", "program", program=fields["program"],
                           artifact=fields["artifact"], file=fields["file"], approval=fields["approval"])
        return {"size": about.st_size, "sha256": known}, piece

    @staticmethod
    def _hash(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as file:
            while piece := file.read(hostgpu.MB):
                digest.update(piece)
        return digest.hexdigest()

    # -- the launcher ------------------------------------------------------------------------------

    def ask(self, question: str, fields: dict, say: Callable[[dict], None]) -> dict:
        """admin.sock. ``who`` is for the record: "page" when a request from Settings started it."""
        who = fields.get("who") if fields.get("who") in ("page", "terminal", *OFF_TEXT) else "terminal"

        def progress(done: int, total: int, text: str) -> None:
            say({"done": int(done), "total": int(total), "text": clean_text(text, 200, self.user)})

        self._used = self._now()
        if question == "status":
            with self._lock:
                run = self._run
                return {"state": self.state, "reason": self.reason, "connected": self.link.connected(),
                        "job": run.job["id"] if run else "", "waiting": len(self.book.waiting()),
                        "paused": sum(1 for job in self.book.jobs if job["state"] == "paused"), "device": self.device,
                        "usage": self.usage()}
        if question in ("test", "ready"):
            return {"result": self.test(progress) if question == "test" else self.ready(progress)}
        if question == "accept":
            again = self.state in ("on", "paused")
            # After an upgrade the server may still be starting, as after a restart of the programs' machine.
            return {"key": self.accept(who, RELINK_HELLO if again or who == "upgrade" else HELLO).hex()}
        if question == "hello":
            seconds = fields.get("seconds")
            return {"hello": self.wait_hello(min(300.0, float(seconds)) if isinstance(seconds, (int, float)) else HELLO)}
        if question == "pause":
            self.pause(who, "Paused in the terminal.")
        elif question == "resume":
            self.resume(who)
        elif question == "off":
            self.off(who, keep_jobs=fields.get("keep_jobs") is True)
        else:
            self.stop_all(who)
        return {}


def serve(home: Path, backend: str) -> int:
    """One service per home; its process id is in run/service.pid."""
    import fcntl

    from .admin import AdminServer

    places = Places(home)
    places.run.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(places.run, 0o700)
    guard = os.open(places.run / "service.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another GPU service is running", file=sys.stderr)
        return 1
    if state.halted(home):
        print("halted", file=sys.stderr)
        return 1
    pid = places.run / "service.pid"
    pid.write_text("%d\n" % os.getpid())
    service = Service(places, load(backend, places))
    admin = AdminServer(places.run / "admin.sock", service.ask)

    def ended(*_) -> None:
        threading.Thread(target=service.off, args=("ended",), name="gpu-signal").start()

    for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(name, ended)
    threading.Thread(target=service.run_clock, name="gpu-clock", daemon=True).start()
    while not service.closed.wait(1.0):
        pass
    time.sleep(0.2)                         # the answer to "off" is on its way
    admin.close()
    pid.unlink(missing_ok=True)
    return 0
