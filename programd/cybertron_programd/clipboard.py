"""Sets the clipboard of the program's X display with xclip, and keeps a copy of a pasted image
in the inbox (SPEC Deviations "Desktop paste").

X has no clipboard storage: whoever owns the CLIPBOARD selection answers every paste. So xclip
reads its stdin, takes the selection, forks, and the forked process stays to serve it. It ends by
itself when another client takes the selection or the X server goes away. It stays in this
unit's cgroup, but the unit has KillMode=process: a restart of programd leaves it running (and the
clipboard intact); stopping the desktop ends it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import shutil
import signal
import tempfile
import time
from pathlib import Path

from cybertron_common import images as imagelib

from .config import Config
from .files import confine_to_home

log = logging.getLogger("programd.clipboard")

XCLIP_TIMEOUT_S = 10


class ClipboardError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def xclip_pids(pgid: int, proc_root: str = "/proc") -> list[int]:
    """Processes of group ``pgid`` that really are xclip. The number alone proves nothing: once
    the group is gone the kernel may give it to an unrelated process."""
    found = []
    with contextlib.suppress(OSError):
        for name in os.listdir(proc_root):
            if not name.isdigit():
                continue
            with contextlib.suppress(OSError, ValueError, IndexError):
                stat = Path(proc_root, name, "stat").read_text(encoding="utf-8", errors="replace")
                # "pid (comm) state ppid pgrp ..."; comm may itself contain spaces and ")"
                comm = stat[stat.index("(") + 1:stat.rindex(")")]
                if comm == "xclip" and int(stat[stat.rindex(")") + 1:].split()[2]) == pgid:
                    found.append(int(name))
    return found


class Clipboard:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._lock = asyncio.Lock()     # pastes take effect in the order they arrive
        self._pgid: int | None = None   # process group of the xclip that serves the last paste

    async def set(self, data: bytes, mime: str | None = None) -> None:
        """``mime`` None: UTF-8 text, otherwise an image of that type."""
        if not self.cfg.display:
            raise ClipboardError(503, "the desktop has no X display")
        xclip = shutil.which("xclip")
        if not xclip:
            raise ClipboardError(500, "xclip is not installed on this machine (apt package: xclip)")
        argv = [xclip, "-selection", "clipboard"]
        if mime:
            argv += ["-t", mime]
        async with self._lock:
            previous, self._pgid = self._pgid, await self._start(argv, data)
            # Normally gone already: losing the selection ends it.
            if previous is not None:
                for pid in xclip_pids(previous):
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGTERM)

    async def _start(self, argv: list[str], data: bytes) -> int:
        """Run xclip until it has the selection and has forked; returns its process group."""
        # A file, not a pipe: the forked xclip inherits stderr and would hold a pipe open forever.
        with tempfile.TemporaryFile() as errors:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=errors,
                    env=self.cfg.child_env(with_secrets=False), start_new_session=True)
            except OSError as exc:
                raise ClipboardError(500, f"could not run xclip: {exc.strerror or exc}") from exc
            try:
                await asyncio.wait_for(self._feed(proc, data), XCLIP_TIMEOUT_S)
            except BaseException as exc:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), 5)
                if isinstance(exc, asyncio.TimeoutError):
                    raise ClipboardError(500, f"xclip did not finish within {XCLIP_TIMEOUT_S} s") from None
                raise
            if proc.returncode != 0:
                errors.seek(0)
                said = errors.read(300).decode("utf-8", "replace").strip()
                raise ClipboardError(500, "xclip could not set the clipboard" + (f": {said}" if said else ""))
        return proc.pid

    @staticmethod
    async def _feed(proc: asyncio.subprocess.Process, data: bytes) -> None:
        assert proc.stdin is not None
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):    # its exit status says why
            proc.stdin.write(data)
            await proc.stdin.drain()
        proc.stdin.close()
        await proc.wait()

    def save(self, data: bytes, info: imagelib.ImageInfo) -> Path:
        """A copy in the inbox, for programs that do not take a pasted image."""
        self.cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
        name = "paste-%s-%s.%s" % (time.strftime("%Y%m%d-%H%M%S", time.gmtime()), secrets.token_hex(3), info.ext)
        path = confine_to_home(self.cfg.home, str(self.cfg.inbox_dir / name))
        tmp = path.with_name(f".{path.name}.part")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        return path
