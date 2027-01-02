"""The guard outside a job: memory, time and disk, and ending the job's process group.

MLX's own memory limit is a guideline, so this is what really stops a job. It looks every two seconds at the physical
footprint of the job's processes, the number Activity Monitor shows; on a Mac that contains the GPU memory too.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from cybertron_common.hostgpu import GB

EVERY = 2.0                     # seconds between two looks
GRACE = 10.0                    # seconds between SIGTERM and SIGKILL
MIN_FREE_GB = 5                 # a job is stopped before the disk is full

MEMORY = "Stopped: the job used more memory than it is allowed (%g GB)."
TIME = "Stopped: the job took longer than it is allowed."
DISK = "Stopped: there is not enough free space on this computer."
BLIND = "Stopped: the job's memory could not be measured."

_PGRP_ONLY = 2                  # PROC_PGRP_ONLY
_USAGE = 4                      # RUSAGE_INFO_V4: 16 bytes of id, then 64-bit numbers
_FOOTPRINT, _PEAK = 7, 28       # ri_phys_footprint, ri_lifetime_max_phys_footprint


def members(group: int) -> list:
    """The process ids of a group."""
    if sys.platform == "darwin":
        room = (ctypes.c_int * 4096)()
        used = ctypes.CDLL(None).proc_listpids(_PGRP_ONLY, group, room, ctypes.sizeof(room))
        return [pid for pid in room[:max(used, 0) // ctypes.sizeof(ctypes.c_int)] if pid > 0]
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if os.getpgid(int(entry.name)) == group:
                found.append(int(entry.name))
        except OSError:
            continue
    return found


def footprint(pid: int) -> tuple[int, int] | None:
    """(bytes now, highest ever) of one process, or None when it is gone."""
    if sys.platform == "darwin":
        room = (ctypes.c_uint64 * 128)()
        if ctypes.CDLL(None).proc_pid_rusage(pid, _USAGE, room) != 0:
            return None
        return room[2 + _FOOTPRINT], room[2 + _PEAK]
    try:
        rows = dict(row.split(":", 1) for row in Path("/proc/%d/status" % pid).read_text().splitlines() if ":" in row)
        return tuple(int(rows[name].split()[0]) * 1024 for name in ("VmRSS", "VmHWM"))
    except (OSError, KeyError, ValueError):
        return None


class Watchdog:
    """The limits of one job. ``look()`` gives the plain sentence of the limit that was passed, or ""."""

    def __init__(self, group: int, folder: Path, *, memory_gb: float, seconds: float, min_free_gb: float = MIN_FREE_GB,
                 clock=time.monotonic, members=members, footprint=footprint, free=None):
        self.group, self.folder = group, folder
        self.memory_gb, self.seconds, self.min_free_gb = memory_gb, seconds, min_free_gb
        self.peak = 0
        self._clock, self._members, self._footprint = clock, members, footprint
        self._free = free or (lambda: shutil.disk_usage(folder).free)
        self._started, self._blind = clock(), 0

    @property
    def peak_gb(self) -> float:
        return round(self.peak / GB, 2)

    def look(self) -> str:
        sizes = [size for size in map(self._footprint, self._members(self.group)) if size]
        now = sum(size[0] for size in sizes)
        # The highest value of a single process also shows what came and went between two looks.
        self.peak = max(self.peak, now, *(size[1] for size in sizes))
        # Nothing to measure is normal once, while a job starts or ends. A guard that stays blind guards nothing.
        self._blind = 0 if sizes else self._blind + 1
        if now > self.memory_gb * GB:
            return MEMORY % self.memory_gb
        if self._clock() - self._started > self.seconds:
            return TIME
        if self._free() < self.min_free_gb * GB:
            return DISK
        return BLIND if self._blind >= 3 else ""


class Process:
    """One job process in a group of its own, without a shell, with its output in a log file."""

    def __init__(self, line: list, folder: Path, env: dict, log: Path):
        # Not through a link: the folder belongs to the job.
        out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            self._child = subprocess.Popen(line, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                           start_new_session=True, close_fds=True)
        finally:
            os.close(out)
        self.group = self._child.pid

    def code(self, timeout: float = 0) -> int | None:
        """The exit code, or None while it runs."""
        try:
            return self._child.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def end(self, grace: float = GRACE) -> None:
        """SIGTERM, then SIGKILL. Comes back when the process is gone."""
        if self.code() is None:
            self._signal(signal.SIGTERM)
            self.code(grace)
        # Always: a job has one process only, but if it ever left another one behind, that ends here too.
        self._signal(signal.SIGKILL)
        self._child.wait()

    def _signal(self, number: int) -> None:
        # While the child is not waited for its number cannot be given to somebody else; afterwards the group only
        # counts as ours while somebody is in it.
        if self._child.returncode is not None and not members(self.group):
            return
        try:
            os.killpg(self.group, number)
        except (ProcessLookupError, PermissionError):
            pass                # gone, or (on a Mac) only a zombie is left


def run(process: Process, guard: Watchdog, *, tick=lambda: None, every: float = EVERY) -> str:
    """Watch until the process ends. The sentence of the limit that ended it, or ""."""
    while process.code(every) is None:
        reason = guard.look()
        if reason:
            process.end(0)
            return reason
        tick()
    return ""
