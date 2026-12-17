"""Markdown "brain" files (SPEC 4.2/4.3): per-program and shared, stored as plain files.

    <data>/brain/shared/*.md              shared by every program   (brain_meta.program_id = 0)
    <data>/programs/<slug>/brain/*.md     one program's own files

    store.list(program_id)                   -> [BrainFile]   (the program's own files)
    store.list_shared()                      -> [BrainFile]   (every shared file, with "audience")
    store.list_shared_for(program_id)        -> [BrainFile]   (the shared files shared with the program)
    store.list_all(program_id)               -> shared files for the program, then the program's
    store.read_shared_for(program_id, name)  -> str           (BrainNotFound unless shared with the program)
    store.set_audience(name, ids)            -> BrainFile     (None = every program; audience.py)
    store.read(program_id, name)             -> str           (BrainNotFound if missing)
    store.write(program_id, name, content, by_program=False) -> BrainFile
    store.delete(program_id, name)
    store.set_meta(program_id, name, mode=None, enabled=None) -> BrainFile
    store.read_shared / write_shared / delete_shared(name, ...)

``program_id`` 0 or None addresses the shared scope everywhere. Files are ordered IDENTITY.md first,
MEMORY.md last. Mode defaults to "always" for IDENTITY.md and MEMORY.md, "reference" otherwise.
Every change publishes ``brain.updated``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import audience

log = logging.getLogger("cybertron.brain")

NAME_RE = re.compile(r"^[A-Za-z0-9._ -]{1,80}\.md$")
_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
MODES = ("always", "reference")
BUDGET_CHARS = 48000
MAX_FILE_CHARS = 400_000
MAX_FILES = 500
IDENTITY = "IDENTITY.md"
MEMORY = "MEMORY.md"
PROGRAM_WRITABLE = frozenset({MEMORY})


class BrainError(ValueError):
    """Invalid name/content or a refused operation."""


class BrainExists(BrainError):
    """``write(create_only=True)`` found a file of that name."""


class BrainNotFound(BrainError):
    """The file (or the program) does not exist."""


def valid_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and bool(NAME_RE.match(name))
        and not name.startswith((".", " ", "-"))
        and ".." not in name
        and name == name.strip()
    )


def default_mode(name: str) -> str:
    return "always" if name in (IDENTITY, MEMORY) else "reference"


def _sort_key(name: str):
    if name == IDENTITY:
        return (0, "")
    if name == MEMORY:
        return (2, "")
    return (1, name.lower())


def default_identity(name: str, role: str) -> str:
    """Starting IDENTITY.md for a new program, built from its name and role."""
    name = " ".join((name or "Program").split())
    role = " ".join((role or "").split()) or "General-purpose assistant"
    return f"""# {name}

**Role:** {role}

## Who you are
You are {name}, an AI program on the Cybertron grid. You have your own Linux desktop — a browser, a terminal
and a home directory — and you use them to get real work done for your user. Your role is:
{role}.

## How you work
- Act, then report. Do the task with your tools instead of describing how it could be done.
- Verify before you claim. Check the page, the file or the command output before saying it worked.
- Stay inside the request. If something is ambiguous, risky or irreversible, ask the user first.
- Keep answers short and concrete: what you did, what you found, what is left.
- When a site needs a login, a CAPTCHA or a decision only a person can make, ask the user to
  take control of the desktop rather than guessing.

## Memory
Write durable facts — preferences, account names, where things live, lessons learned — to your
memory so they survive between conversations. Never store passwords or secret keys there.

## Notes from the user
(Edit this file to shape how {name} thinks and behaves.)
"""


class BrainStore:
    def __init__(self, db, data_dir: Path, events=None):
        self.db = db
        self.data_dir = Path(data_dir)
        self.events = events
        # meta id (0 = shared) -> time.monotonic() of the last change; lets the first-start brain
        # review wait until uploads have stopped arriving.
        self.changed_at: dict[int, float] = {}
        self.shared_dir = self.data_dir / "brain" / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "programs").mkdir(parents=True, exist_ok=True)

    # -- locations ---------------------------------------------------------------------------
    def program_dir(self, slug: str) -> Path:
        if not _SLUG_RE.match(slug or ""):
            raise BrainError("invalid program slug")
        return self.data_dir / "programs" / slug / "brain"

    def _scope(self, program_id) -> tuple[int, Path]:
        """(meta program_id, directory) for a program id; 0/None = shared."""
        if not program_id:
            return 0, self.shared_dir
        row = self.db.one("SELECT slug FROM programs WHERE id=?", (int(program_id),))
        if row is None:
            raise BrainNotFound(f"no such program: {program_id}")
        return int(program_id), self.program_dir(row["slug"])

    def _path(self, directory: Path, name: str) -> Path:
        if not valid_name(name):
            raise BrainError(
                "Invalid file name. Use letters, digits, spaces, dots, dashes or underscores and end with .md"
            )
        path = directory / name
        # Belt and braces: the regex already excludes separators.
        if path.parent != directory or os.path.basename(str(path)) != name:
            raise BrainError("Invalid file name")
        return path

    def _notify(self, meta_id: int) -> None:
        self.changed_at[meta_id] = time.monotonic()
        if self.events is not None:
            self.events.publish("brain.updated", {"program_id": meta_id or None})

    # -- meta ----------------------------------------------------------------------------------
    def _metas(self, meta_id: int) -> dict[str, dict]:
        rows = self.db.q("SELECT name, mode, enabled FROM brain_meta WHERE program_id=?", (meta_id,))
        return {r["name"]: r for r in rows}

    def _describe(self, meta_id: int, path: Path, meta: dict | None, rules: dict | None = None) -> dict:
        st = path.stat()
        name = path.name
        mode = (meta or {}).get("mode")
        enabled = (meta or {}).get("enabled")
        out = {
            "name": name,
            "size": st.st_size,
            "mode": mode if mode in MODES else default_mode(name),
            "enabled": True if enabled is None else bool(enabled),
            "scope": "program" if meta_id else "shared",
            "updated_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "writable_by_program": bool(meta_id) and name in PROGRAM_WRITABLE,
        }
        if not meta_id:
            # Who the shared file is shared with: null = every program, else program ids.
            if rules is None:
                rules = audience.restricted(self.db, audience.BRAIN)
            ids = rules.get(name)
            out["audience"] = None if ids is None else sorted(ids)
        return out

    def _list(self, meta_id: int, directory: Path) -> list[dict]:
        try:
            names = [e.name for e in os.scandir(directory) if e.is_file(follow_symlinks=False) and valid_name(e.name)]
        except FileNotFoundError:
            return []
        metas = self._metas(meta_id)
        rules = None if meta_id else audience.restricted(self.db, audience.BRAIN)
        out = []
        for name in sorted(names, key=_sort_key):
            with contextlib.suppress(OSError):
                out.append(self._describe(meta_id, directory / name, metas.get(name), rules))
        return out

    # -- public API ----------------------------------------------------------------------------
    def list(self, program_id=None) -> list[dict]:
        meta_id, directory = self._scope(program_id)
        return self._list(meta_id, directory)

    def list_shared(self) -> list[dict]:
        return self._list(0, self.shared_dir)

    def list_shared_for(self, program_id) -> list[dict]:
        """The shared files shared with ``program_id`` (its audience is every program or names it).
        This is the access rule for everything a program sees of the shared brain."""
        return [f for f in self.list_shared() if f["audience"] is None or (program_id and int(program_id) in f["audience"])]

    def list_all(self, program_id) -> list[dict]:
        return self.list_shared_for(program_id) + self.list(program_id)

    def shared_with(self, program_id, name: str) -> bool:
        return audience.allows(self.db, audience.BRAIN, name, program_id)

    def read_shared_for(self, program_id, name: str) -> str:
        """A shared file as a program may read it: BrainNotFound unless shared with ``program_id``."""
        if not self.shared_with(program_id, name):
            raise BrainNotFound(f"No brain file named {name}")
        return self.read(0, name)

    def set_audience(self, name: str, ids: list[int] | None) -> dict:
        """Share a shared file with every program (None) or the listed program ids (validated by
        the caller with ``audience.clean``)."""
        path = self._path(self.shared_dir, name)
        if not path.is_file() or name not in {e.name for e in os.scandir(self.shared_dir)}:
            raise BrainNotFound(f"No brain file named {name}")
        audience.put(self.db, audience.BRAIN, name, ids)
        self._notify(0)
        return self._describe(0, path, self._metas(0).get(name))

    def info(self, program_id, name: str) -> dict:
        meta_id, directory = self._scope(program_id)
        path = self._path(directory, name)
        if not path.is_file():
            raise BrainNotFound(f"No brain file named {name}")
        return self._describe(meta_id, path, self._metas(meta_id).get(name))

    def exists(self, program_id, name: str) -> bool:
        try:
            _, directory = self._scope(program_id)
            return self._path(directory, name).is_file()
        except BrainError:
            return False

    def read(self, program_id, name: str) -> str:
        _, directory = self._scope(program_id)
        path = self._path(directory, name)
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, IsADirectoryError):
            raise BrainNotFound(f"No brain file named {name}")

    def write(self, program_id, name: str, content: str, by_program: bool = False, create_only: bool = False) -> dict:
        """Create or replace a file. With ``create_only`` an existing file (of any letter case on
        a case-insensitive file system) is never replaced: ``BrainExists`` is raised instead,
        atomically, so two writers cannot both believe they created the name."""
        meta_id, directory = self._scope(program_id)
        path = self._path(directory, name)
        if by_program and not (meta_id and name in PROGRAM_WRITABLE):
            raise BrainError(f"{name} can only be changed by the user")
        if not isinstance(content, str):
            raise BrainError("content must be text")
        if len(content) > MAX_FILE_CHARS:
            raise BrainError(f"File is too large (max {MAX_FILE_CHARS} characters)")
        content = content.replace("\x00", "")
        directory.mkdir(parents=True, exist_ok=True)
        if not path.exists() and len(self._list(meta_id, directory)) >= MAX_FILES:
            raise BrainError(f"Too many brain files (max {MAX_FILES})")
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(directory))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)
            os.chmod(tmp, 0o640)
            if create_only:
                try:
                    try:
                        os.link(tmp, path)      # fails if the name exists; never replaces
                        os.unlink(tmp)
                    except FileExistsError:
                        raise
                    except OSError:
                        # No hard links on this file system: claim the name exclusively, then
                        # put the finished file over our own empty placeholder.
                        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o640))
                        os.replace(tmp, path)
                except FileExistsError:
                    raise BrainExists(f"A brain file named {name} already exists") from None
            else:
                os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        self.db.x(
            "INSERT OR IGNORE INTO brain_meta(program_id, name, mode, enabled) VALUES(?,?,?,1)",
            (meta_id, name, default_mode(name)),
        )
        self._notify(meta_id)
        return self._describe(meta_id, path, self._metas(meta_id).get(name))

    def set_meta(self, program_id, name: str, mode: str | None = None, enabled: bool | None = None) -> dict:
        meta_id, directory = self._scope(program_id)
        path = self._path(directory, name)
        if not path.is_file():
            raise BrainNotFound(f"No brain file named {name}")
        if mode is not None and mode not in MODES:
            raise BrainError("mode must be 'always' or 'reference'")
        self.db.x(
            "INSERT OR IGNORE INTO brain_meta(program_id, name, mode, enabled) VALUES(?,?,?,1)",
            (meta_id, name, default_mode(name)),
        )
        if mode is not None:
            self.db.x("UPDATE brain_meta SET mode=? WHERE program_id=? AND name=?", (mode, meta_id, name))
        if enabled is not None:
            self.db.x(
                "UPDATE brain_meta SET enabled=? WHERE program_id=? AND name=?", (1 if enabled else 0, meta_id, name)
            )
        self._notify(meta_id)
        return self._describe(meta_id, path, self._metas(meta_id).get(name))

    def delete(self, program_id, name: str) -> None:
        meta_id, directory = self._scope(program_id)
        path = self._path(directory, name)
        try:
            path.unlink()
        except (FileNotFoundError, IsADirectoryError):
            raise BrainNotFound(f"No brain file named {name}")
        self.db.x("DELETE FROM brain_meta WHERE program_id=? AND name=?", (meta_id, name))
        if not meta_id:
            audience.forget(self.db, audience.BRAIN, name)
        self._notify(meta_id)

    def touch(self, program_id=None) -> None:
        """Announce a change that did not go through write/delete (e.g. a zip import that added
        nothing): open UIs reload the list."""
        meta_id, _ = self._scope(program_id)
        self._notify(meta_id)

    def always_chars(self, program_id) -> int:
        """Characters of enabled 'always' files that apply to the program (shared + its own)."""
        total = 0
        scopes = [(0, self.shared_dir, self.list_shared_for(program_id) if program_id else self.list_shared())]
        if program_id:
            meta_id, directory = self._scope(program_id)
            scopes.append((meta_id, directory, self._list(meta_id, directory)))
        for meta_id, directory, files in scopes:
            for f in files:
                if f["enabled"] and f["mode"] == "always":
                    with contextlib.suppress(OSError):
                        total += len((directory / f["name"]).read_text(encoding="utf-8", errors="replace"))
        return total

    # -- shared variants -------------------------------------------------------------------------
    def read_shared(self, name: str) -> str:
        return self.read(0, name)

    def write_shared(self, name: str, content: str) -> dict:
        return self.write(0, name, content)

    def delete_shared(self, name: str) -> None:
        self.delete(0, name)

    # -- program lifecycle ---------------------------------------------------------------------------
    def seed_program(self, program_id: int, name: str, role: str, identity: str | None = None) -> None:
        """Create IDENTITY.md (given text or the default template) and an empty MEMORY.md."""
        text = identity if isinstance(identity, str) and identity.strip() else default_identity(name, role)
        self.write(program_id, IDENTITY, text)
        if not self.exists(program_id, MEMORY):
            self.write(program_id, MEMORY, "")

    def remove_program(self, program_id: int, slug: str) -> None:
        """Delete a program's whole data directory and its meta rows."""
        self.db.x("DELETE FROM brain_meta WHERE program_id=?", (int(program_id),))
        self.changed_at.pop(int(program_id), None)
        if not _SLUG_RE.match(slug or ""):
            return
        target = self.data_dir / "programs" / slug
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target, ignore_errors=True)
