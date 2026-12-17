"""How busy the grid machine is (``GET /api/host``, SPEC 4.3): memory, CPU count and load, disk.

Platform-neutral and cheap: it reads ``/proc/meminfo``, ``os.cpu_count()``, ``os.getloadavg()``
and ``os.statvfs`` - no subprocesses - and caches the answer for a few seconds. Every source that
is missing (the macOS dev fake, a container without ``/proc``) gives ``null`` for its fields
instead of an error. Nothing secret or identifying is returned: no paths, no host names, fixed
disk labels only.
"""

from __future__ import annotations

import os
import re
import time
from typing import Callable

CACHE_SECONDS = 5.0

# When a "pressure" flag is raised (shown as a hint in Settings > About).
MEMORY_LOW_FRACTION = 0.15
MEMORY_LOW_MB = 768
DISK_LOW_FRACTION = 0.10
DISK_LOW_GB = 3.0
LOAD_HIGH_FACTOR = 1.5

MEMINFO = "/proc/meminfo"
OSRELEASE = "/proc/sys/kernel/osrelease"
LIMA_CIDATA = "/mnt/lima-cidata"

_LINE_RE = re.compile(r"^([A-Za-z0-9_()]+):\s+(\d+)(?:\s+kB)?\s*$")


def parse_meminfo(text: str) -> dict[str, int]:
    """``/proc/meminfo`` text -> {key: kB}. Lines that do not parse are skipped."""
    out: dict[str, int] = {}
    for line in (text or "").splitlines():
        match = _LINE_RE.match(line.strip())
        if match:
            out[match.group(1)] = int(match.group(2))
    return out


def _read(path: str) -> str | None:
    try:
        with open(path, "r", encoding="ascii", errors="replace") as fh:
            return fh.read(65536)
    except OSError:
        return None


def detect_platform(read: Callable[[str], str | None] = _read,
                    ismount: Callable[[str], bool] = os.path.ismount) -> str:
    """"wsl", "lima" (the macOS launcher's VM) or "linux"."""
    release = (read(OSRELEASE) or "").lower()
    if "microsoft" in release or "wsl" in release:
        return "wsl"
    try:
        if ismount(LIMA_CIDATA):
            return "lima"
    except OSError:
        pass
    return "linux"


def memory_block(info: dict[str, int]) -> tuple[dict, dict]:
    total = info.get("MemTotal")
    available = info.get("MemAvailable")
    if available is None and total is not None and "MemFree" in info:
        # kernels before 3.14 have no MemAvailable
        available = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
    if total:
        avail = min(max(available or 0, 0), total)
        memory = {"total_mb": total // 1024, "available_mb": avail // 1024,
                  "used_pct": round(100 * (total - avail) / total)}
    else:
        memory = {"total_mb": None, "available_mb": None, "used_pct": None}
    swap_total, swap_free = info.get("SwapTotal"), info.get("SwapFree")
    if swap_total is not None and swap_free is not None:
        swap = {"total_mb": swap_total // 1024, "used_mb": max(swap_total - swap_free, 0) // 1024}
    else:
        swap = {"total_mb": None, "used_mb": None}
    return memory, swap


def disk_entry(label: str, st) -> dict:
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used_pct = round(100 * (total - free) / total) if total else None
    return {"label": label, "total_gb": round(total / 1e9, 1), "free_gb": round(free / 1e9, 1), "used_pct": used_pct}


def pressure(memory: dict, disks: list[dict], load: list | None, cpus: int | None) -> dict:
    mem = False
    if memory.get("total_mb") and memory.get("available_mb") is not None:
        avail, total = memory["available_mb"], memory["total_mb"]
        mem = avail < MEMORY_LOW_MB or avail < MEMORY_LOW_FRACTION * total
    disk = False
    for entry in disks:
        if entry.get("total_gb"):
            free, total = entry["free_gb"], entry["total_gb"]
            disk = disk or free < DISK_LOW_GB or free < DISK_LOW_FRACTION * total
    cpu = bool(load and cpus and load[1] > LOAD_HIGH_FACTOR * cpus)
    return {"memory": mem, "disk": disk, "cpu": cpu}


def snapshot(data_dir: str | os.PathLike | None, *, programs_running: int | None = None,
             read: Callable[[str], str | None] = _read,
             statvfs: Callable = os.statvfs, stat: Callable = os.stat,
             loadavg: Callable = os.getloadavg, cpu_count: Callable = os.cpu_count,
             ismount: Callable[[str], bool] = os.path.ismount) -> dict:
    """One reading. The keyword arguments other than ``programs_running`` exist for the tests."""
    memory, swap = memory_block(parse_meminfo(read(MEMINFO) or ""))
    try:
        cpus = cpu_count()
    except Exception:
        cpus = None
    try:
        load = [round(float(x), 2) for x in loadavg()]
    except (OSError, AttributeError):
        load = None
    disks: list[dict] = []
    try:
        disks.append(disk_entry("system", statvfs("/")))
    except OSError:
        pass
    if data_dir is not None:
        try:
            if stat(str(data_dir)).st_dev != stat("/").st_dev:
                disks.append(disk_entry("data", statvfs(str(data_dir))))
        except OSError:
            pass
    return {
        "platform": detect_platform(read, ismount),
        "cpus": cpus,
        "load": load,
        "memory": memory,
        "swap": swap,
        "disks": disks,
        "programs_running": programs_running,
        "pressure": pressure(memory, disks, load, cpus),
    }


class HostInfo:
    """``snapshot`` with a short cache, so a dozen open tabs cost one reading every few seconds."""

    def __init__(self, data_dir, *, ttl: float = CACHE_SECONDS, clock: Callable[[], float] = time.monotonic,
                 reader: Callable[..., dict] = snapshot):
        self.data_dir = data_dir
        self.ttl = ttl
        self.clock = clock
        self.reader = reader
        self._at: float | None = None
        self._value: dict | None = None

    def get(self, programs_running: int | None = None) -> dict:
        now = self.clock()
        if self._value is None or self._at is None or now - self._at >= self.ttl:
            self._value = self.reader(self.data_dir)
            self._at = now
        out = dict(self._value)
        out["programs_running"] = programs_running
        return out
