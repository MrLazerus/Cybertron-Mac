"""File tools (run with the program's own permissions) and the home-confined path resolver used
by the HTTP file endpoints."""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
import time
from pathlib import Path
from typing import Callable

from cybertron_common import images as imagelib

from .config import Config
from .result import ToolError, ToolResult

READ_DEFAULT_LIMIT = 2000
READ_MAX_LINE_CHARS = 2000
BINARY_REFUSE_BYTES = 1024 * 1024
WRITE_MAX_BYTES = 20 * 1024 * 1024
LIST_MAX_ENTRIES = 500
READ_MAX_OUTPUT_CHARS = 2 * 1024 * 1024         # a single file_read never builds more text
_READ_LINE_BYTES = READ_MAX_LINE_CHARS * 4 + 2  # most bytes of one line ever held in memory
_READ_SKIP_BYTES = 64 * 1024
# errno values for which a temp file + rename can never work but an in-place write might
_IN_PLACE_ERRNOS = (errno.EACCES, errno.EPERM, errno.EROFS, errno.ENAMETOOLONG)


class PathOutsideHome(Exception):
    pass


def confine_to_home(home: Path, raw: str | None, default: Path | None = None) -> Path:
    """Resolve `raw` (absolute, ~-prefixed or relative to home) with symlinks followed and
    refuse anything that ends up outside the program's home."""
    home_real = Path(os.path.realpath(home))
    if raw is None or raw == "":
        target = default if default is not None else home_real
    else:
        if "\x00" in raw:
            raise PathOutsideHome("invalid path")
        if raw == "~" or raw.startswith("~/"):
            target = home_real / raw[2:]
        else:
            target = Path(raw)
            if not target.is_absolute():
                target = home_real / target
    resolved = Path(os.path.realpath(target))
    if resolved != home_real and home_real not in resolved.parents:
        raise PathOutsideHome("path is outside the program's home directory")
    return resolved


def list_entries(directory: Path) -> list[dict]:
    """Directory listing for the HTTP API: dirs first, then files, by name."""
    entries: list[dict] = []
    with os.scandir(directory) as it:
        for entry in it:
            try:
                st = entry.stat(follow_symlinks=True)
            except OSError:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
            is_dir = stat.S_ISDIR(st.st_mode)
            entries.append({
                "name": entry.name,
                "type": "dir" if is_dir else "file",
                "size": 0 if is_dir else int(st.st_size),
                "mtime": int(st.st_mtime),
            })
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
    return entries


def _human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "K", "M", "G", "T"):
        if size < 1024 or unit == "T":
            return f"{int(size)}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{n}B"


class FileTools:
    """file_read / file_write / file_edit / file_list. Relative paths are resolved against the
    shell's current working directory (supplied by `cwd_getter`)."""

    def __init__(self, cfg: Config, cwd_getter: Callable[[], Path]):
        self.cfg = cfg
        self._cwd = cwd_getter

    def _path(self, raw: str | None, default_cwd: bool = False) -> Path:
        if raw is None or str(raw).strip() == "":
            if default_cwd:
                return self._cwd()
            raise ToolError("path is required")
        raw = str(raw)
        if "\x00" in raw:
            raise ToolError("invalid path")
        if raw == "~" or raw.startswith("~/"):
            return self.cfg.home / raw[2:]
        p = Path(raw)
        return p if p.is_absolute() else self._cwd() / p

    def _plain(self, p: Path) -> Path:
        """Where `p` really is, for a write that the user has not been asked about (the server says so with
        `plain_only`, see server/cybertron/outside.py). The server only sees the text of a path; the shell's current
        folder and links can lead somewhere else. Refuses what the computer runs or reads by itself."""
        real = Path(os.path.realpath(p))
        for base in (self.cfg.home, Path("/tmp")):
            try:
                parts = real.relative_to(os.path.realpath(base)).parts
            except ValueError:
                continue
            if parts[:2] == (".cybertron", "inbox"):
                parts = parts[2:]
            if parts[:1] == ("bin",) or any(part.startswith(".") for part in parts):
                break
            return real
        raise ToolError(f"Nothing was written. {real} is a place where the user has to approve a change first. "
                        "Call the tool again with this full path, and the user is asked.")

    @staticmethod
    def _oserror(exc: OSError, path: Path) -> ToolError:
        return ToolError(f"{path}: {exc.strerror or exc}")

    def _open(self, p: Path) -> int:
        return os.open(p, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))

    def _open_regular(self, p: Path):
        """Open `p` for reading and return (binary file object, stat). Only regular files are
        accepted, and the check is made on the open descriptor: O_NONBLOCK keeps the open
        itself from blocking on a FIFO that the path may have been swapped for."""
        try:
            fd = self._open(p)
        except OSError as exc:
            if exc.errno == errno.EISDIR:
                raise ToolError(f"{p} is a directory; use file_list") from exc
            raise self._oserror(exc, p) from exc
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                raise ToolError(f"{p} is a directory; use file_list")
            if not stat.S_ISREG(st.st_mode):
                raise ToolError(f"{p} is not a regular file (it is a pipe, socket or device); "
                                "use shell tools for it")
            return os.fdopen(fd, "rb"), st
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise

    # ---- file_read ----------------------------------------------------------------------------
    def read(self, path: str, offset: int | None = None, limit: int | None = None) -> ToolResult:
        """Line-numbered text. Memory stays bounded whatever the file looks like: lines are
        read in capped chunks (the rest of an over-long line is skipped, not loaded) and the
        result stops at READ_MAX_OUTPUT_CHARS."""
        p = self._path(path)
        start = max(1, int(offset or 1))
        count = max(1, min(int(limit or READ_DEFAULT_LIMIT), 20000))
        lines: list[str] = []
        total = 0
        emitted = 0
        more = False
        fh, st = self._open_regular(p)
        size = st.st_size
        try:
            with fh:
                probe = fh.read(8192)
                if b"\x00" in probe:
                    big = " (over 1 MB)" if size > BINARY_REFUSE_BYTES else ""
                    raise ToolError(f"{p} is a binary file, {size} bytes{big}; not shown. "
                                    "Inspect it with shell tools (file, xxd, strings) instead.")
                fh.seek(0)
                while True:
                    chunk = fh.readline(_READ_LINE_BYTES)
                    if not chunk:
                        break
                    total += 1
                    extra = 0
                    if not chunk.endswith(b"\n"):
                        # over-long line (or the last line): skip to its end without keeping it
                        while True:
                            rest = fh.readline(_READ_SKIP_BYTES)
                            extra += len(rest)
                            if not rest or rest.endswith(b"\n"):
                                break
                    if total < start:
                        continue
                    if len(lines) >= count or emitted >= READ_MAX_OUTPUT_CHARS:
                        more = True
                        break
                    line = chunk.decode("utf-8", "replace").rstrip("\r\n")
                    if extra or len(line) > READ_MAX_LINE_CHARS:
                        line = (line[:READ_MAX_LINE_CHARS]
                                + f" [... line cut, {len(chunk) + extra} bytes]")
                    lines.append(f"{total:>6}\t{line}")
                    emitted += len(line) + 8
        except OSError as exc:
            raise self._oserror(exc, p) from exc
        if not lines:
            if total == 0:
                return ToolResult(ok=True, text=f"{p} is empty (0 bytes).", meta={"lines": 0})
            return ToolResult(ok=True, text=f"{p}: no lines at offset {start} (file has {total} lines).",
                              meta={"lines": 0})
        footer = ""
        if more:
            nxt = start + len(lines)
            footer = f"\n[more lines follow — continue with offset={nxt}]"
        header = f"{p} ({size} bytes), lines {start}-{start + len(lines) - 1}:\n"
        return ToolResult(ok=True, text=header + "\n".join(lines) + footer,
                          meta={"lines": len(lines), "truncated": more})

    # ---- image_view ---------------------------------------------------------------------------
    def image_view(self, path: str) -> ToolResult:
        """The picture in a file, for the model to look at. Paths are resolved exactly as for
        file_read and the same only-regular-files rule applies; what counts as a picture is
        decided from the bytes (never the name), with the limits of a chat attachment. The
        text carries the facts a model without vision has to make do with."""
        p = self._path(path)
        limit = imagelib.MAX_IMAGE_BYTES
        fh, st = self._open_regular(p)
        try:
            with fh:
                if st.st_size > limit:
                    raise ToolError(f"{p} is {st.st_size} bytes; image_view takes images of at most "
                                    f"{limit} bytes (10 MB). Make a smaller copy with shell tools first.")
                data = fh.read(limit + 1)           # bounded even if the file is growing
        except OSError as exc:
            raise self._oserror(exc, p) from exc
        try:
            info = imagelib.inspect(data, limit)
        except imagelib.ImageError as exc:
            raise ToolError(f"{p} cannot be viewed: {exc}. image_view takes {imagelib.ACCEPTED} "
                            "images; convert other formats with shell tools first.") from exc
        res = ToolResult(ok=True, text=f"{p}: {info.label} image, {info.width}x{info.height} px, {info.size} bytes.",
                         meta={"mime": info.mime, "width": info.width, "height": info.height, "bytes": info.size,
                               "path": str(p)})
        res.add_image(data, info.mime)
        return res

    # ---- file_write ---------------------------------------------------------------------------
    def write(self, path: str, content: str, plain_only: bool = False) -> ToolResult:
        p = self._path(path)
        if plain_only:
            p = self._plain(p)
        if not isinstance(content, str):
            raise ToolError("content must be a string")
        data = content.encode("utf-8")
        if len(data) > WRITE_MAX_BYTES:
            raise ToolError(f"content too large ({len(data)} bytes; limit {WRITE_MAX_BYTES})")
        if p.is_dir():
            raise ToolError(f"{p} is a directory")
        existed = p.exists()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(p, data)
        except OSError as exc:
            raise self._oserror(exc, p) from exc
        verb = "Overwrote" if existed else "Created"
        return ToolResult(ok=True, text=f"{verb} {p} ({len(data)} bytes, {content.count(chr(10)) + (1 if content and not content.endswith(chr(10)) else 0)} lines).",
                          meta={"bytes": len(data), "path": str(p)})

    @staticmethod
    def _atomic_write(p: Path, data: bytes, original: bytes | None = None) -> None:
        """Write via a temp file in the same directory (fsynced, then renamed over the target),
        keeping the mode of an existing file. A failed write never touches the target.

        Only when the temp file cannot be created or renamed for a reason that has nothing to
        do with space or I/O (no write permission on the directory, read-only directory entry,
        name too long) is the file rewritten in place. That path cannot be atomic; if it fails
        part-way the previous content (`original`, when the caller has it) is put back."""
        target = Path(os.path.realpath(p)) if p.is_symlink() else p
        mode = None
        try:
            st = target.stat()
        except OSError:
            st = None
        if st is not None:
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, "not a regular file (pipe, socket or device); "
                                            "use shell tools to write to it")
            mode = stat.S_IMODE(st.st_mode)
        tmp = target.with_name(f".{target.name}.ct-{os.getpid()}-{secrets.token_hex(4)}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            # an existing file's content must not be readable more widely while it is in the temp file
            fd = os.open(tmp, flags, 0o666 if mode is None else 0o600)
        except OSError as exc:
            if exc.errno not in _IN_PLACE_ERRNOS:
                raise
            FileTools._write_in_place(target, data, original)
            return
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                if mode is not None:
                    os.fchmod(fh.fileno(), mode)
                try:
                    os.fsync(fh.fileno())          # also surfaces ENOSPC before the rename
                except OSError as exc:
                    if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                        raise
            try:
                os.replace(tmp, target)
            except OSError as exc:
                # e.g. sticky directory with a target we may write but not replace
                if exc.errno not in (errno.EACCES, errno.EPERM):
                    raise
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                FileTools._write_in_place(target, data, original)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    @staticmethod
    def _write_in_place(target: Path, data: bytes, original: bytes | None) -> None:
        """Non-atomic fallback of _atomic_write for a writable file in a directory we cannot
        create files in."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(target, flags, 0o666)          # no O_TRUNC yet: check what we opened first
        with os.fdopen(fd, "wb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise OSError(errno.EINVAL, "not a regular file")
            try:
                fh.truncate(0)
                fh.write(data)
                fh.flush()
            except OSError as exc:
                restored = False
                if original is not None:
                    with contextlib.suppress(OSError):
                        fh.seek(0)
                        fh.truncate(0)
                        fh.write(original)
                        fh.flush()
                        restored = True
                state = ("its previous content was restored" if restored
                         else "the file may now be empty or incomplete")
                raise OSError(exc.errno, f"{exc.strerror or exc} — the directory is not writable, "
                              f"so the file had to be rewritten in place and that failed; {state}") from exc

    # ---- file_edit ----------------------------------------------------------------------------
    def edit(self, path: str, old: str, new: str, replace_all: bool = False, plain_only: bool = False) -> ToolResult:
        p = self._path(path)
        if plain_only:
            p = self._plain(p)
        if not isinstance(old, str) or not isinstance(new, str):
            raise ToolError("old and new must be strings")
        if old == "":
            raise ToolError("old must not be empty (use file_write to create a file)")
        if old == new:
            raise ToolError("old and new are identical; nothing to change")
        too_big = (f"{p} is larger than {WRITE_MAX_BYTES} bytes; file_edit will not load it. "
                   "Edit it with shell tools (sed, python) instead.")
        fh, st = self._open_regular(p)
        try:
            with fh:
                if st.st_size > WRITE_MAX_BYTES:
                    raise ToolError(too_big)
                raw = fh.read(WRITE_MAX_BYTES + 1)     # bounded even if the file is growing
        except OSError as exc:
            raise self._oserror(exc, p) from exc
        if len(raw) > WRITE_MAX_BYTES:
            raise ToolError(too_big)
        if b"\x00" in raw[:8192]:
            raise ToolError(f"{p} is a binary file; file_edit only works on text")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolError(f"{p} is not valid UTF-8 text; edit it with shell tools") from exc
        count = text.count(old)
        if count == 0:
            hint = ""
            if old.strip() and old.strip() in text:
                hint = " (the text exists with different leading/trailing whitespace)"
            elif "\r\n" in text and "\r\n" not in old and old.replace("\n", "\r\n") in text:
                hint = " (the file uses Windows line endings: \\r\\n)"
            raise ToolError(f"old text not found in {p}{hint}. Read the file and copy the exact text.")
        if count > 1 and not replace_all:
            raise ToolError(f"old text occurs {count} times in {p}. Add surrounding context to make "
                            "it unique, or set replace_all=true.")
        updated = (text.replace(old, new) if replace_all else text.replace(old, new, 1)).encode("utf-8")
        del text
        if len(updated) > WRITE_MAX_BYTES:
            raise ToolError(f"the edited file would be {len(updated)} bytes (limit {WRITE_MAX_BYTES}); "
                            "nothing was changed")
        try:
            self._atomic_write(p, updated, original=raw)
        except OSError as exc:
            raise self._oserror(exc, p) from exc
        n = count if replace_all else 1
        return ToolResult(ok=True, text=f"Edited {p}: {n} replacement{'s' if n != 1 else ''}.",
                          meta={"replacements": n, "path": str(p)})

    # ---- file_list ----------------------------------------------------------------------------
    def list(self, path: str | None = None) -> ToolResult:
        p = self._path(path, default_cwd=True)
        if not p.exists():
            raise ToolError(f"{p}: no such file or directory")
        if not p.is_dir():
            st = p.stat()
            return ToolResult(ok=True, text=f"{p} is a file ({st.st_size} bytes).", meta={"count": 1})
        try:
            entries = list_entries(p)
        except OSError as exc:
            raise self._oserror(exc, p) from exc
        lines = [f"{p}/ — {len(entries)} entries"]
        for e in entries[:LIST_MAX_ENTRIES]:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["mtime"]))
            if e["type"] == "dir":
                lines.append(f"dir   {'-':>8}  {when}  {e['name']}/")
            else:
                lines.append(f"file  {_human_size(e['size']):>8}  {when}  {e['name']}")
        if len(entries) > LIST_MAX_ENTRIES:
            lines.append(f"[... {len(entries) - LIST_MAX_ENTRIES} more entries not shown]")
        if not entries:
            lines.append("(empty)")
        return ToolResult(ok=True, text="\n".join(lines), meta={"count": len(entries)})
