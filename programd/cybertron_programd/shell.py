"""Shell tools: shell_exec (persistent cwd, timeout, cancel, transcript), background jobs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import signal
import time
from dataclasses import dataclass
from pathlib import Path

from cybertron_common.redact import Redactor, secret_values
from cybertron_common.toolspecs import SHELL_TIMEOUT_DEFAULT, SHELL_TIMEOUT_MAX

from .config import Config
from .result import ToolError, ToolResult

log = logging.getLogger("programd.shell")

LOG_ROTATE_BYTES = 2 * 1024 * 1024
OUTPUT_HEAD_BYTES = 256 * 1024       # kept from the start of a command's output
OUTPUT_TAIL_BYTES = 256 * 1024       # kept from the end
JOB_TAIL_BYTES = 8000
KILL_GRACE_S = 2.0
DRAIN_AFTER_EXIT_S = 0.5             # background children may hold the pipe open
MAX_DETACHED_DRAINS = 16             # output pipes of finished commands still being drained
CLOSE_GRACE_S = 1.5                  # daemon shutdown: SIGTERM -> SIGKILL for foreground commands
JOB_RECORDS_KEPT = 200               # finished-job records (<id>.json) are pruned beyond this


class TerminalLog:
    """Append-only transcript at ~/.cybertron/terminal.log, shown live on the program's desktop by
    `tail -F`. Rotated to terminal.log.1 when it passes 2 MB."""

    def __init__(self, path: Path, max_bytes: int = LOG_ROTATE_BYTES):
        self.path = path
        self.max_bytes = max_bytes
        self._secrets: dict[str, str] = {}
        self._filter = Redactor({}).byte_stream()

    def hide(self, secrets: dict[str, str]) -> None:
        """``{value: name}`` of what must not be in it from now on. It is on the screen all the time."""
        if secrets != self._secrets:
            self._append(self._filter.flush())
            self._secrets, self._filter = dict(secrets), Redactor(secrets).byte_stream()

    def write(self, data: str | bytes) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        self._append(self._filter.feed(data))

    def _append(self, data: bytes) -> None:
        if not data:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed(len(data))
            with open(self.path, "ab") as fh:
                fh.write(data)
        except OSError as exc:           # transcript must never break a tool call
            log.warning("terminal log write failed: %s", exc)

    def _rotate_if_needed(self, incoming: int) -> None:
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size + incoming <= self.max_bytes:
            return
        backup = self.path.with_name(self.path.name + ".1")
        with contextlib.suppress(OSError):
            os.replace(self.path, backup)
        with open(self.path, "ab") as fh:
            fh.write(b"[terminal log rotated; older output is in terminal.log.1]\n")


class _OutputBuffer:
    """Keeps the head and the tail of a byte stream within fixed memory."""

    def __init__(self) -> None:
        self.head = bytearray()
        self.tail = bytearray()
        self.dropped = 0

    def add(self, data: bytes) -> None:
        room = OUTPUT_HEAD_BYTES - len(self.head)
        if room > 0:
            self.head += data[:room]
            data = data[room:]
        if data:
            self.tail += data
            over = len(self.tail) - OUTPUT_TAIL_BYTES
            if over > 0:
                del self.tail[:over]
                self.dropped += over

    def text(self) -> str:
        head = self.head.decode("utf-8", "replace")
        if not self.tail:
            return head
        tail = self.tail.decode("utf-8", "replace")
        if self.dropped:
            return f"{head}\n[... {self.dropped} bytes of output dropped ...]\n{tail}"
        return head + tail


class _MarkerFilter:
    """Splits the live stream into visible output and the trailing cwd marker
    (<MARK>path<END>), coping with the marker being split across chunks."""

    def __init__(self, mark: bytes, end: bytes):
        self.mark = mark
        self.end = end
        self.pending = b""
        self.in_marker = False
        self.cwd: str | None = None

    def feed(self, data: bytes) -> bytes:
        """Return the bytes that are safe to show now."""
        self.pending += data
        if self.in_marker:
            self._try_finish()
            return b""
        idx = self.pending.find(self.mark)
        if idx >= 0:
            visible = self.pending[:idx]
            self.pending = self.pending[idx + len(self.mark):]
            self.in_marker = True
            self._try_finish()
            return visible
        # hold back a possible partial marker at the end
        keep = 0
        for n in range(min(len(self.mark) - 1, len(self.pending)), 0, -1):
            if self.pending.endswith(self.mark[:n]):
                keep = n
                break
        visible = self.pending[:len(self.pending) - keep]
        self.pending = self.pending[len(self.pending) - keep:]
        return visible

    def _try_finish(self) -> None:
        idx = self.pending.find(self.end)
        if idx >= 0 and self.cwd is None:
            self.cwd = self.pending[:idx].decode("utf-8", "replace")

    def flush(self) -> bytes:
        """Stream ended: anything held back that was not a marker is ordinary output."""
        if self.in_marker:
            return b""
        out, self.pending = self.pending, b""
        return out


@dataclass
class _Running:
    proc: asyncio.subprocess.Process
    pgid: int
    cancelled: bool = False


@dataclass
class _Job:
    job_id: str
    command: str
    proc: asyncio.subprocess.Process
    pgid: int
    log_path: Path
    started: float
    killed: bool = False
    start_ticks: int | None = None


@dataclass
class _Drain:
    """The output pipe of a finished shell_exec that background children still hold open."""
    task: asyncio.Task
    transport: asyncio.BaseTransport
    command: str


def _kill_group(pgid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _start_ticks(pid: int) -> int | None:
    """Start time of a process (field 22 of /proc/<pid>/stat) — tells a job's shell apart from
    an unrelated process that later got the same pid. None when unknown (no /proc, gone)."""
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:
            data = fh.read(4096)
        return int(data[data.rindex(b")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def group_alive(pgid: int, start_ticks: int | None = None) -> bool:
    """Is the process group `pgid` — the one whose leader started at `start_ticks` — still
    there? While any member lives the kernel cannot reuse the leader's pid, so the only
    impostor is a new process that reused the pid after the whole group ended; its start time
    differs."""
    if not isinstance(pgid, int) or pgid <= 1 or pgid in (os.getpid(), os.getpgrp()):
        return False
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    if start_ticks is not None:
        now = _start_ticks(pgid)
        if now is not None and now != start_ticks:
            return False
    return True


async def terminate_pgid(pgid: int, start_ticks: int | None = None,
                         grace: float = KILL_GRACE_S) -> bool:
    """terminate_group() for a group we hold no Process object for (a job started by an
    earlier programd): SIGTERM, wait for the group to empty, SIGKILL what is left. Returns True
    when the group is gone."""
    if not group_alive(pgid, start_ticks):
        return True
    _kill_group(pgid, signal.SIGTERM)
    for sig_after in (signal.SIGKILL, None):
        deadline = time.monotonic() + (grace if sig_after else 3.0)
        while time.monotonic() < deadline:
            if not group_alive(pgid, start_ticks):
                return True
            await asyncio.sleep(0.05)
        if sig_after:
            _kill_group(pgid, sig_after)
    return not group_alive(pgid, start_ticks)


async def wait_exit(proc: asyncio.subprocess.Process, timeout: float) -> bool:
    """Wait for the process itself to exit. Unlike Process.wait() this does not also wait for
    its output pipe to close, which background children may hold open indefinitely."""
    deadline = time.monotonic() + timeout
    delay = 0.01
    while proc.returncode is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(delay, remaining))
        delay = min(delay * 1.5, 0.1)
    return True


async def terminate_group(proc: asyncio.subprocess.Process, pgid: int,
                          grace: float = KILL_GRACE_S) -> None:
    """SIGTERM the process group, then SIGKILL whatever is left after the grace period."""
    _kill_group(pgid, signal.SIGTERM)
    await wait_exit(proc, grace)
    _kill_group(pgid, signal.SIGKILL)      # also reaps stragglers that ignored SIGTERM
    await wait_exit(proc, 5)


class ShellManager:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.cwd: Path = cfg.home
        self.tlog = TerminalLog(cfg.terminal_log)
        self.bash = "/bin/bash"
        self._running: dict[str, _Running] = {}
        self._jobs: dict[str, _Job] = {}
        self._drains: list[_Drain] = []
        self.kill_at_close = True

    # ---- helpers ----------------------------------------------------------------------------
    def _env(self, with_secrets: bool = True) -> dict[str, str]:
        env = self.cfg.child_env(with_secrets)
        env.update({
            "TERM": "dumb",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "SYSTEMD_PAGER": "",
            "DEBIAN_FRONTEND": "noninteractive",
            "NO_COLOR": "1",
        })
        return env

    def _argv(self, script: str) -> list[str]:
        """How a shell_exec command is started; the Code tab puts something in front (code.py)."""
        return [self.bash, "-lc", script]

    async def _terminate(self, proc: asyncio.subprocess.Process, pgid: int) -> None:
        await terminate_group(proc, pgid)

    def _began(self, proc: asyncio.subprocess.Process) -> None:
        """A shell_exec command has been started; the Code tab keeps track of it (code.py)."""

    def _hide_secrets(self) -> None:
        try:
            self.tlog.hide(secret_values(self.cfg.program_env_vars()))
        except OSError as exc:
            log.warning("the variables could not be read: %s", exc)

    def _check_bash(self) -> None:
        if not os.access(self.bash, os.X_OK):
            raise ToolError("bash is not installed at /bin/bash on this machine.")

    def resolve_cwd(self, cwd: str | None) -> tuple[Path, str]:
        """Pick the directory for the next command. Returns (dir, note)."""
        note = ""
        if cwd:
            target = Path(os.path.expanduser(cwd))
            if not target.is_absolute():
                target = self.cwd / target
            if not target.is_dir():
                raise ToolError(f"cwd does not exist or is not a directory: {target}")
            return target, note
        if not self.cwd.is_dir():
            note = f"(previous working directory {self.cwd} no longer exists; using {self.cfg.home})\n"
            self.cwd = self.cfg.home
        return self.cwd, note

    # ---- shell_exec ---------------------------------------------------------------------------
    async def exec(self, call_id: str, command: str, timeout_s: int = SHELL_TIMEOUT_DEFAULT,
                   cwd: str | None = None) -> ToolResult:
        if not isinstance(command, str) or not command.strip():
            raise ToolError("command must be a non-empty string")
        self._check_bash()
        timeout_s = max(1, min(int(timeout_s or SHELL_TIMEOUT_DEFAULT), SHELL_TIMEOUT_MAX))
        run_dir, note = self.resolve_cwd(cwd)

        token = secrets.token_hex(8)
        mark = f"\x1eCYCWD-{token}:".encode()
        end = b"\x1e"
        # The EXIT trap reports the final working directory even when the command calls `exit`.
        script = (
            f"trap 'printf \"\\036CYCWD-{token}:%s\\036\" \"$PWD\"' EXIT\n"
            f"{command}\n"
        )
        started = time.monotonic()
        self._hide_secrets()
        self.tlog.write(f"\n$ {command}\n")
        # programd owns the output pipe itself (instead of stdout=PIPE) so that it can keep
        # draining it, and finally close it, independently of the bash process: children
        # started with `&` inherit the write end and may outlive the command by hours.
        loop = asyncio.get_running_loop()
        read_fd, write_fd = os.pipe()
        stream = asyncio.StreamReader(limit=2 ** 16, loop=loop)
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *self._argv(script),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=write_fd,
                    stderr=asyncio.subprocess.STDOUT,
                    cwd=str(run_dir),
                    env=self._env(),
                    start_new_session=True,
                )
            finally:
                os.close(write_fd)
        except OSError as exc:
            os.close(read_fd)
            self.tlog.write(f"[failed to start: {exc}]\n")
            raise ToolError(f"could not start bash: {exc}") from exc
        except BaseException:
            os.close(read_fd)
            raise
        running = _Running(proc=proc, pgid=proc.pid)
        self._running[call_id] = running
        self._began(proc)
        try:
            transport, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(stream, loop=loop), os.fdopen(read_fd, "rb", 0))
        except BaseException:
            self._running.pop(call_id, None)
            with contextlib.suppress(OSError):
                os.close(read_fd)
            await asyncio.shield(self._terminate(proc, running.pgid))
            raise
        buf = _OutputBuffer()
        filt = _MarkerFilter(mark, end)
        detached = False                      # True once the tool result has been cut off

        async def pump() -> None:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                if detached:
                    # late output of background children: transcript only, never paused
                    self.tlog.write(chunk)
                    continue
                visible = filt.feed(chunk)
                if visible:
                    buf.add(visible)
                    self.tlog.write(visible)

        reader = asyncio.create_task(pump(), name=f"shell-pump-{call_id}")
        timed_out = False
        try:
            if not await wait_exit(proc, timeout_s):
                timed_out = True
                await self._terminate(proc, running.pgid)
            # The shell is gone; give the pipe a moment (background children may keep it open).
            try:
                await asyncio.wait_for(asyncio.shield(reader), DRAIN_AFTER_EXIT_S)
            except asyncio.TimeoutError:
                pass
        except asyncio.CancelledError:
            await asyncio.shield(self._terminate(proc, running.pgid))
            raise
        finally:
            # Runs on every path (normal exit, timeout, cancel): the pipe is either at EOF and
            # closed now, or handed to a detached drain that keeps reading it — never left
            # open and unread, which would freeze whichever child fills it next.
            detached = True
            if reader.done():
                transport.close()
                if not reader.cancelled() and reader.exception() is not None:
                    log.warning("reading command output failed: %r", reader.exception())
            else:
                self._detach_drain(reader, transport, command)
            self._running.pop(call_id, None)
        still_open = not reader.done()

        rest = filt.flush()
        if rest:
            buf.add(rest)
            self.tlog.write(rest)

        if filt.cwd and not timed_out and not running.cancelled:
            new_cwd = Path(filt.cwd)
            if new_cwd.is_dir():
                self.cwd = new_cwd
        elif cwd:
            self.cwd = run_dir

        elapsed = time.monotonic() - started
        output = buf.text()
        if output and not output.endswith("\n"):
            self.tlog.write("\n")
        code = proc.returncode
        meta = {"exit_code": code, "cwd": str(self.cwd), "duration_s": round(elapsed, 2)}
        if still_open:
            meta["background_output"] = True
            output = (output + ("" if not output or output.endswith("\n") else "\n") +
                      "(processes started by this command are still running in the background; "
                      "their further output goes to the terminal log (~/.cybertron/terminal.log) "
                      "only — use shell_background for long-running commands)")

        if running.cancelled:
            self.tlog.write("[cancelled]\n")
            return ToolResult(ok=False, text=f"{note}Command cancelled.\n{output}".rstrip(),
                              meta={**meta, "cancelled": True})
        if timed_out:
            self.tlog.write(f"[timed out after {timeout_s}s — killed]\n")
            text = (f"{note}Command timed out after {timeout_s} s and was killed. "
                    "Use a larger timeout_s (max 1800) or shell_background for long-running "
                    f"commands.\n{output}").rstrip()
            return ToolResult(ok=False, text=text, meta={**meta, "timed_out": True})

        if code is not None and code < 0:
            try:
                signame = signal.Signals(-code).name
            except ValueError:
                signame = f"signal {-code}"
            status = f"exit code: {128 - code} (killed by {signame})"
        else:
            status = f"exit code: {code}"
        if code != 0:
            self.tlog.write(f"[{status}]\n")
        body = output if output.strip() else "(no output)"
        return ToolResult(ok=True, text=f"{note}{status}\n{body}".rstrip(), meta=meta)

    def _detach_drain(self, task: asyncio.Task, transport: asyncio.BaseTransport, command: str) -> None:
        """Keep draining a finished command's output pipe (into the terminal log) until every
        writer has gone, then close it. Simply closing the read end instead would SIGPIPE a
        backgrounded server on its next log line."""
        drain = _Drain(task=task, transport=transport, command=command[:80])
        self._drains.append(drain)

        def _finished(_t: asyncio.Task) -> None:
            drain.transport.close()
            with contextlib.suppress(ValueError):
                self._drains.remove(drain)
            if not _t.cancelled() and _t.exception() is not None:
                log.warning("output drain failed: %r", _t.exception())

        task.add_done_callback(_finished)
        while len(self._drains) > MAX_DETACHED_DRAINS:
            oldest = self._drains.pop(0)
            log.warning("too many commands left background output pipes open; closing the oldest "
                        "(%r) — its processes get SIGPIPE on their next write", oldest.command)
            self.tlog.write(f"[programd stopped collecting background output of: {oldest.command}]\n")
            oldest.task.cancel()               # the done callback closes the pipe

    async def cancel(self, call_id: str) -> bool:
        running = self._running.get(call_id)
        if not running:
            return False
        running.cancelled = True
        await self._terminate(running.proc, running.pgid)
        return True

    # ---- background jobs ------------------------------------------------------------------------
    # A job outlives the daemon: programd restarts on every resource change (the unit uses
    # KillMode=process), so each job also has a small record on disk, <id>.json next to its
    # <id>.log, from which a later programd can still report on it and kill it.
    def _record_path(self, job_id: str) -> Path:
        return self.cfg.jobs_dir / f"{job_id}.json"

    def _write_record(self, job: _Job) -> None:
        record = {"job_id": job.job_id, "pid": job.proc.pid, "pgid": job.pgid, "command": job.command,
                  "started": job.started, "start_ticks": job.start_ticks}
        path = self._record_path(job.job_id)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh)
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("could not write job record %s: %s", path, exc)
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    def _load_record(self, job_id: str) -> dict | None:
        """Record of a job started by an earlier programd. The file lives in the program's home, so it
        is untrusted input: everything is type-checked, and the only thing ever done with it
        is signalling a process group with this daemon's own (program) uid."""
        try:
            with open(self._record_path(job_id), "rb") as fh:
                data = json.loads(fh.read(65536).decode("utf-8", "replace"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        pgid, ticks, started = data.get("pgid"), data.get("start_ticks"), data.get("started")
        if isinstance(pgid, bool) or not isinstance(pgid, int) or not 1 < pgid < 2 ** 31:
            return None
        if isinstance(ticks, bool) or not isinstance(ticks, int):
            ticks = None
        if isinstance(started, bool) or not isinstance(started, (int, float)):
            started = None
        return {"pgid": pgid, "start_ticks": ticks, "started": started,
                "command": str(data.get("command") or "")[:2000]}

    def _forget_record(self, job_id: str) -> None:
        with contextlib.suppress(OSError):
            self._record_path(job_id).unlink()

    def _prune_records(self) -> None:
        """Drop the oldest records of jobs that are no longer running (their logs stay)."""
        try:
            paths = sorted(self.cfg.jobs_dir.glob("*.json"), key=lambda q: q.stat().st_mtime)
        except OSError:
            return
        for path in paths[:max(0, len(paths) - JOB_RECORDS_KEPT)]:
            job_id = path.stem
            if job_id in self._jobs and self._jobs[job_id].proc.returncode is None:
                continue
            rec = self._load_record(job_id)
            if rec is None or not group_alive(rec["pgid"], rec["start_ticks"]):
                self._forget_record(job_id)

    async def background(self, command: str) -> ToolResult:
        if not isinstance(command, str) or not command.strip():
            raise ToolError("command must be a non-empty string")
        self._check_bash()
        run_dir, note = self.resolve_cwd(None)
        self.cfg.jobs_dir.mkdir(parents=True, exist_ok=True)
        job_id = secrets.token_hex(3)
        while (self.cfg.jobs_dir / f"{job_id}.log").exists():
            job_id = secrets.token_hex(3)
        log_path = self.cfg.jobs_dir / f"{job_id}.log"
        try:
            with open(log_path, "wb") as out:
                proc = await asyncio.create_subprocess_exec(
                    self.bash, "-lc", command,
                    stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=asyncio.subprocess.STDOUT,
                    cwd=str(run_dir), env=self._env(), start_new_session=True,
                )
        except OSError as exc:
            raise ToolError(f"could not start background job: {exc}") from exc
        job = _Job(job_id, command, proc, proc.pid, log_path, time.time(),
                   start_ticks=_start_ticks(proc.pid))
        self._jobs[job_id] = job
        self._write_record(job)
        self._prune_records()
        self._hide_secrets()
        self.tlog.write(f"\n$ {command} &\n[background job {job_id}, pid {proc.pid}, output: {log_path}]\n")
        return ToolResult(
            ok=True,
            text=(f"{note}Started background job.\njob_id: {job_id}\npid: {proc.pid}\n"
                  f"output file: {log_path}\nUse shell_job to read its output or kill it."),
            meta={"job_id": job_id, "pid": proc.pid},
        )

    @staticmethod
    def _tail(path: Path, limit: int = JOB_TAIL_BYTES) -> str:
        try:
            size = path.stat().st_size
            with open(path, "rb") as fh:
                if size > limit:
                    fh.seek(size - limit)
                data = fh.read(limit)
        except OSError as exc:
            return f"(could not read output: {exc})"
        text = data.decode("utf-8", "replace")
        if size > limit:
            text = f"[... earlier output omitted; full log: {path} ...]\n{text}"
        return text if text.strip() else "(no output yet)"

    async def _earlier_job(self, job_id: str, action: str, log_path: Path) -> ToolResult:
        """shell_job for a job this daemon did not start itself (programd was restarted since)."""
        rec = self._load_record(job_id)
        alive = rec is not None and group_alive(rec["pgid"], rec["start_ticks"])
        command = f"command: {rec['command']}\n" if rec and rec["command"] else ""
        tail = f"--- output tail ---\n{self._tail(log_path)}"
        if not alive:
            self._forget_record(job_id)
            return ToolResult(ok=True, text=(
                f"job {job_id}: finished (it was started before the tool daemon restarted, so "
                f"its exit code is unknown).\n{command}{tail}"), meta={"running": False})
        assert rec is not None
        if action == "kill":
            gone = await terminate_pgid(rec["pgid"], rec["start_ticks"])
            if not gone:
                raise ToolError(f"job {job_id}: could not kill process group {rec['pgid']}")
            self._forget_record(job_id)
            self.tlog.write(f"[background job {job_id} killed]\n")
            return ToolResult(ok=True, text=f"job {job_id}: killed.\n{tail}", meta={"running": False})
        since = f"running for {int(time.time() - rec['started'])} s" if rec["started"] else "running"
        return ToolResult(ok=True, text=(
            f"job {job_id}: {since} (process group {rec['pgid']}; started before the tool daemon "
            f"restarted, still running)\n{command}{tail}"), meta={"running": True, "exit_code": None})

    async def job(self, job_id: str, action: str = "read") -> ToolResult:
        job_id = str(job_id or "").strip()
        if not job_id or not all(c in "0123456789abcdef" for c in job_id) or len(job_id) > 16:
            raise ToolError("job_id must be the id returned by shell_background")
        action = action or "read"
        if action not in ("read", "kill"):
            raise ToolError("action must be 'read' or 'kill'")
        job = self._jobs.get(job_id)
        log_path = self.cfg.jobs_dir / f"{job_id}.log"
        if job is None:
            if log_path.exists() or self._record_path(job_id).exists():
                return await self._earlier_job(job_id, action, log_path)
            known = ", ".join(sorted(self._jobs)) or "none"
            raise ToolError(f"unknown job_id {job_id!r}. Known jobs: {known}")

        if action == "kill":
            if job.proc.returncode is None:
                job.killed = True
                await terminate_group(job.proc, job.pgid)
                self.tlog.write(f"[background job {job_id} killed]\n")
                state = "killed"
            else:
                # the shell exited; make sure nothing it spawned lingers (the start-time check
                # keeps a recycled pid from being signalled)
                await terminate_pgid(job.pgid, job.start_ticks)
                state = f"already finished (exit code {job.proc.returncode})"
            self._forget_record(job_id)
            return ToolResult(ok=True, text=f"job {job_id}: {state}.\n--- output tail ---\n"
                                            f"{self._tail(job.log_path)}",
                              meta={"running": False})

        code = job.proc.returncode
        if code is None:
            state = f"running for {int(time.time() - job.started)} s (pid {job.proc.pid})"
        elif job.killed:
            state = "killed"
        else:
            state = f"finished, exit code {code}"
        return ToolResult(
            ok=True,
            text=f"job {job_id}: {state}\ncommand: {job.command}\n--- output tail ---\n{self._tail(job.log_path)}",
            meta={"running": code is None, "exit_code": code},
        )

    async def close(self) -> None:
        """Daemon shutdown (idempotent; called from serve() and again from the app cleanup).

        Foreground shell_exec calls are stopped — their HTTP callers are going away — with
        SIGTERM and then SIGKILL, because under KillMode=process nobody else would reap them.
        Background jobs are deliberately left running: they survive a programd restart, and the
        next daemon finds them through their <id>.json records."""
        running = list(self._running.values())
        for item in running:
            item.cancelled = True
            _kill_group(item.pgid, signal.SIGTERM)
        if running:
            deadline = time.monotonic() + CLOSE_GRACE_S
            while time.monotonic() < deadline and any(r.proc.returncode is None for r in running):
                await asyncio.sleep(0.05)
            for item in running if self.kill_at_close else ():
                _kill_group(item.pgid, signal.SIGKILL)
        drains, self._drains = self._drains, []
        for drain in drains:
            drain.task.cancel()                # done callback closes the pipe
        for drain in drains:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await drain.task
