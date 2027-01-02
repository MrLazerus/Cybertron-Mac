"""The record of everything the GPU part did: JSON lines, each with the hash of the one before it.

The chain shows that the file was edited. It does not stop the owner's own account from editing it, so the newest hash
also goes to the system log now and then, and ``verify`` compares the two. The system log keeps its entries for a
limited time only: it is a witness for recent changes.

Only this module writes the chain. The launcher is bash and also runs before any Python is installed; it leaves plain
lines in ``audit-waiting.jsonl``, and the next append takes them in, in order, marked as noted by the launcher.
Never put in here: the key, the contents of a dataset or of a file.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from cybertron_common.hostgpu import canonical, clean_text, sha256

from .state import stamp

FILE, WAITING, LOCK = "audit.jsonl", "audit-waiting.jsonl", "run/audit.lock"
FIRST = "0" * 64
EVENT = re.compile(r"[a-z][a-z0-9_.-]{0,39}")
WITNESS_EVERY = 50
TAG = "cybertron-gpu"
_MAX_WAITING = 1024 * 1024
Witness = Callable[[str], None]


def system_log(line: str) -> None:
    """One line for the log of the system. Never fails its caller: the file is the record, this is the witness."""
    try:
        subprocess.run(["/usr/bin/logger", "-t", TAG, line], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def system_log_lines(days: int = 7) -> list[str]:
    """What system_log wrote in the last days, as far as the system still has it. Empty when it cannot be read."""
    if sys.platform != "darwin":
        return []
    try:
        done = subprocess.run(
            ["/usr/bin/log", "show", "--last", "%dd" % days, "--style", "ndjson", "--predicate",
             'process == "logger" AND eventMessage BEGINSWITH "%s "' % TAG],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=90, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    lines = []
    for raw in done.stdout.decode("utf-8", "replace").splitlines():
        try:
            lines.append(str(json.loads(raw).get("eventMessage") or ""))
        except (ValueError, AttributeError):
            continue
    return lines


def _hash(entry: dict) -> str:
    return sha256(canonical({key: value for key, value in entry.items() if key != "hash"}))


class AuditLog:
    def __init__(self, home: Path, *, user: str = "", witness: Witness = system_log, now: Callable[[], float] | None = None):
        self.home, self.path, self.waiting = home, home / FILE, home / WAITING
        self._user, self._witness, self._now = user, witness, now

    @contextmanager
    def _locked(self):
        """The service and a ``gpu log`` in the terminal are two processes."""
        lock = self.home / LOCK
        lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    # -- writing -------------------------------------------------------------------------------

    def add(self, event: str, text: str, who: str = "", *, witness: bool = False, **data) -> dict:
        """One entry. ``data``: numbers, ids and digests; texts are cleaned."""
        with self._locked():
            last = self._last()
            last, moved = self._take_waiting(last)
            entry = self._append(last, event, text, who, data)
        if witness or moved or entry["seq"] % WITNESS_EVERY == 0:
            self._tell(entry)
        return entry

    def take_waiting(self) -> None:
        with self._locked():
            last = self._last()
            last, moved = self._take_waiting(last)
        if moved:
            self._tell(last)

    def _tell(self, entry: dict) -> None:
        self._witness("%s %s %d %s" % (TAG, self._chain(), entry["seq"], entry["hash"]))

    def _chain(self) -> str:
        """Names this file in the system log, where another Cybertron home may write too."""
        with open(self.path, "rb") as file:
            try:
                return str(json.loads(file.readline(64 * 1024))["hash"])[:16]
            except (ValueError, KeyError, TypeError):
                return "unreadable"

    def _append(self, last: dict | None, event: str, text: str, who: str, data: dict, at: str = "",
                noted_by: str = "") -> dict:
        if not EVENT.fullmatch(event):
            raise ValueError("not an event name: %r" % event)
        entry = {"seq": last["seq"] + 1 if last else 1, "at": at or stamp(self._now() if self._now else None),
                 "event": event, "text": clean_text(text, 1000, self._user), "who": clean_text(who, 40),
                 "prev": last["hash"] if last else FIRST}
        if noted_by:
            entry["noted_by"] = noted_by
        if data:
            entry["data"] = {key: clean_text(value, 300, self._user) if isinstance(value, str) else value
                             for key, value in data.items()}
        entry["hash"] = _hash(entry)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, canonical(entry) + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        return entry

    def _last(self) -> dict | None:
        """The newest entry. A line that was cut off when the power went is removed, and that is written down."""
        try:
            with open(self.path, "rb") as file:
                size = file.seek(0, os.SEEK_END)
                file.seek(max(0, size - 256 * 1024))
                tail = file.read()
        except FileNotFoundError:
            return None
        if not tail:
            return None
        cut = b""
        if not tail.endswith(b"\n"):
            cut = tail[tail.rfind(b"\n") + 1:]
            os.truncate(self.path, size - len(cut))
            tail = tail[:len(tail) - len(cut)]
        lines = tail.splitlines()
        last = None
        if lines:
            try:
                found = json.loads(lines[-1])
                last = {"seq": int(found["seq"]), "hash": str(found["hash"])}
            except (ValueError, KeyError, TypeError):
                # Somebody edited it. Go on in a way that verify() reports and never repairs silently.
                last = {"seq": len(lines), "hash": sha256(lines[-1])}
        if cut:
            last = self._append(last, "log.cut", "A line that was not written completely was removed.", "", {})
        return last

    def _take_waiting(self, last: dict | None) -> tuple[dict | None, bool]:
        """Renamed first, so that a line the launcher writes meanwhile is not lost."""
        taken = self.waiting.with_suffix(".taken")
        try:
            if not taken.exists():
                os.rename(self.waiting, taken)
            with open(taken, "rb") as file:
                raw = file.read(_MAX_WAITING)
        except FileNotFoundError:
            return last, False
        for line in raw.splitlines():
            try:
                note = json.loads(line)
                event, text, at = note["event"], str(note["text"]), str(note["at"])[:32]
                good = bool(EVENT.fullmatch(event))
            except (ValueError, KeyError, TypeError):
                good = False
            if good:
                last = self._append(last, event, text, str(note.get("who") or ""), {}, at, "launcher")
            else:
                last = self._append(last, "log.unreadable", "A line of the launcher could not be read.", "", {},
                                    noted_by="launcher")
        taken.unlink()
        return last, True

    # -- reading -------------------------------------------------------------------------------

    def entries(self) -> list[dict]:
        out = []
        try:
            with open(self.path, "rb") as file:
                for line in file:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        entry = None
                    out.append(entry if isinstance(entry, dict) else {})
        except FileNotFoundError:
            pass
        return out

    def tail(self, count: int = 100) -> list[dict]:
        """The newest entries in the form the page shows, oldest first."""
        return [{"at": str(entry.get("at") or "")[:32], "event": str(entry.get("event") or "")[:40],
                 "text": clean_text(str(entry.get("text") or ""), 300, self._user)}
                for entry in self.entries()[-count:] if entry]

    def verify(self, witnesses: list[str] | None = None) -> dict:
        """{"ok", "entries", "line", "text"}. ``witnesses``: what system_log_lines() found, when that is wanted."""
        entries, prev = self.entries(), FIRST
        for number, entry in enumerate(entries, 1):
            try:
                good = (entry.get("seq") == number and entry.get("prev") == prev and entry.get("hash") == _hash(entry))
            except (TypeError, ValueError):
                good = False
            if not good:
                return {"ok": False, "entries": len(entries), "line": number,
                        "text": "The record does not add up at line %d: a line was changed or removed." % number}
            prev = entry["hash"]
        chain = entries[0]["hash"][:16] if entries else ""
        for line in witnesses or ():
            words = line.split()
            if len(words) != 4 or words[0] != TAG or words[1] != chain or not words[2].isdecimal():
                continue
            number = int(words[2])
            if number > len(entries) or number < 1 or entries[number - 1]["hash"] != words[3]:
                return {"ok": False, "entries": len(entries), "line": number,
                        "text": "The record does not match what the log of this Mac says about line %d." % number}
        return {"ok": True, "entries": len(entries), "line": 0, "text": "The record is complete and unchanged."}
