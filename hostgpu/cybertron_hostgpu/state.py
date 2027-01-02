"""Small files that outlive the service, and the marks the launcher and the service share.

The launcher reads ``state.json`` with plutil, so its keys are flat and it never holds the key of the link.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

HALT, LOCK = "HALT", "LOCK"             # present means: stopped for safety, locked
ADMIN_LOCK = Path("/Library/Cybertron/lock-gpu")
ALIVE = "run/helper-alive"              # the helper touches it each round
END_JOBS = "run/end-jobs"               # somebody turned it off: jobs kept over an upgrade do not go on either
STATE, JOBS = "state.json", "jobs.json"


def stamp(moment: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


def write_json(path: Path, data: object) -> None:
    """Beside the old one and renamed, so that a stop in the middle leaves the old one."""
    fresh = path.with_name(path.name + ".new")
    fd = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(data, file, allow_nan=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(fresh, path)


def read_json(path: Path, default):
    """``default`` when the file is missing, unreadable or of another kind."""
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def halted(home: Path) -> bool:
    return (home / HALT).exists()


def locked_by_administrator() -> bool:
    return ADMIN_LOCK.exists()


def halt(home: Path) -> None:
    (home / HALT).touch(mode=0o600)


def helper_heard(home: Path) -> float:
    """When the helper was last alive, in the clock of time.time(). 0: never."""
    try:
        return (home / ALIVE).stat().st_mtime
    except OSError:
        return 0.0
