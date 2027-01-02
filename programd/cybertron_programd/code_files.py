"""Reading and writing files for the Code tab, when somebody else may be changing folders at the same moment.

A path is checked first (``confine_to_home``, with links followed) and used afterwards. In between, a program could put a
link in the place of one of its folders, and the file would be another one. So every folder on the way is opened by itself
here, and none of them may be a link by then."""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
from pathlib import Path

from .config import Config
from .files import FileTools

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_FOLDER = os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC | getattr(os, "O_PATH", os.O_RDONLY)


class HomeFiles(FileTools):
    """Takes only paths below ``home`` that have been resolved already."""

    def __init__(self, cfg: Config, home: Path):
        super().__init__(cfg, lambda: home)
        self.home = home

    def _folder(self, p: Path) -> int:
        """The open folder that the file is in."""
        fd = os.open(self.home, _FOLDER)
        try:
            for part in p.relative_to(self.home).parent.parts:
                inner = os.open(part, _FOLDER, dir_fd=fd)
                os.close(fd)
                fd = inner
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _open(self, p: Path) -> int:
        if p == self.home:
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(p))
        folder = self._folder(p)
        try:
            return os.open(p.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | _CLOEXEC, dir_fd=folder)
        finally:
            os.close(folder)

    def _atomic_write(self, p: Path, data: bytes, original: bytes | None = None) -> None:       # type: ignore[override]
        """A new file that takes the place of the old one, with its mode. Never in place: then half of it could be lost."""
        folder = self._folder(p)
        try:
            try:
                st = os.stat(p.name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st is not None and not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, "not a regular file (pipe, socket, device or link)")
            name = f".cybertron-{secrets.token_hex(8)}.tmp"
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC, 0o666 if st is None else 0o600, dir_fd=folder)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    if st is not None:
                        os.fchmod(fh.fileno(), stat.S_IMODE(st.st_mode))
                    try:
                        os.fsync(fh.fileno())
                    except OSError as exc:
                        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                            raise
                os.replace(name, p.name, src_dir_fd=folder, dst_dir_fd=folder)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=folder)
                raise
        finally:
            os.close(folder)
