"""Datasets on the host: one .jsonl file of a known form, checked line by line before a trainer sees it."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from cybertron_common.hostgpu import MB, HostGpuError, check_dataset

# What looks like a secret. Only ever counted. The server has its own scan for the keys it knows; this is the second look.
_PATTERNS = {
    "keys": re.compile(
        r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{20,}"
        r"|\bgh[opusr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}|\bglpat-[A-Za-z0-9_-]{20,}"
        r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bAIza[A-Za-z0-9_-]{30,}|\bxox[a-z]-[A-Za-z0-9-]{10,}|\bhf_[A-Za-z0-9]{30,}"
        r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
        r"|-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----"),
    "emails": re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,4}\.[A-Za-z]{2,24}\b"),
    "phones": re.compile(r"(?<![\w.+-])(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,4}\)[ .-]?|\d{3}[ .-])\d{3}[ .-]?\d{4}(?![\w.-])"),
}


def open_plain(path: Path):
    """A regular file with one name, never through a link, for reading bytes."""
    try:
        number = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise HostGpuError("The file could not be opened.") from None
    found = os.fstat(number)
    if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
        os.close(number)
        raise HostGpuError("This is not an ordinary file.")
    return os.fdopen(number, "rb")


def check(path: Path) -> dict:
    """{"lines", "bytes", "form", "secrets": {"keys", "emails", "phones"}}; the three are numbers of lines."""
    secrets = dict.fromkeys(_PATTERNS, 0)

    def count(number: int, raw: str, row: dict) -> None:
        # Looked at as text, not as JSON: a key may be written with \\u escapes there.
        text = "\n".join(_texts(row))
        for name, pattern in _PATTERNS.items():
            secrets[name] += bool(pattern.search(text))

    with open_plain(path) as file:
        size = os.fstat(file.fileno()).st_size
        found = check_dataset(file, size, count)
    return {**found, "bytes": size, "secrets": secrets}


def _texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def note_path(path: Path) -> Path:
    """What is known about a dataset stands beside it. An id never starts with "_", so the names cannot meet."""
    return path.with_name("_%s.json" % path.name.removesuffix(".jsonl"))


def store(source: Path, target: Path) -> dict:
    """Check ``source`` and move it to ``target``. The old file of that name stays until the new one is complete."""
    info = check(source)
    os.chmod(source, 0o600)
    write_json(note_path(target), {**info, "changed": source.lstat().st_mtime_ns})
    os.replace(source, target)
    return info


def info(path: Path) -> dict | None:
    """What store() found out, or None when that is not there or belongs to another file."""
    known = read_json(note_path(path))
    try:
        found = path.lstat()
    except OSError:
        return None
    if (not stat.S_ISREG(found.st_mode) or not isinstance(known, dict)
            or (known.get("bytes"), known.get("changed")) != (found.st_size, found.st_mtime_ns)):
        return None
    return known


def read_json(path: Path, limit: int = 4 * MB) -> object:
    """The content of a JSON file of ours, or None."""
    try:
        with open_plain(path) as file:
            raw = file.read(limit + 1)
        return json.loads(raw.decode("utf-8")) if len(raw) <= limit else None
    except (HostGpuError, OSError, ValueError, RecursionError):
        return None


def write_json(path: Path, value: object) -> None:
    """Written beside the old one and renamed, so that a stop in the middle leaves the old one."""
    number, name = tempfile.mkstemp(prefix="_new-", dir=path.parent)
    try:
        with os.fdopen(number, "w", encoding="utf-8") as file:
            json.dump(value, file, sort_keys=True)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def copy(source: Path, target: Path) -> None:
    """For a job: a copy of its own in its own folder."""
    with open_plain(source) as file, open(target, "xb") as out:
        shutil.copyfileobj(file, out, MB)
