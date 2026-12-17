"""Peer authentication for the per-program unix sockets (programd.sock, vnc.sock).

``/run/cybertron/<slug>/`` is owned by the program, so the *path* of a socket proves nothing: the program
can replace the entry with a symlink to another program's socket, which the control server (member of
every run dir's group) would happily follow. What cannot be forged is who is listening: the
kernel reports the credentials of the process that created the listening socket. Both clients
therefore require, on the *connected* socket, that the peer's uid is exactly the uid of
``program-<slug>`` (group membership is not enough). Checking the path with lstat instead would be a
time-of-check/time-of-use race.

    verifier = PeerVerifier()                      # real: pwd lookup of program-<slug>
    verifier = PeerVerifier(expected_uid=lambda slug: os.getuid())   # tests
    verifier.check(sock, slug, "programd")             # raises PeerCredError (a PermissionError)

Where the platform has no peer-credential socket option the check is skipped (development
machines only; the product runs on Linux).
"""

from __future__ import annotations

import logging
import socket
import struct
import sys
import time
from typing import Callable

log = logging.getLogger("cybertron.peercred")

try:
    from cybertron_common.paths import program_user as _program_user
except Exception:  # pragma: no cover
    def _program_user(slug: str) -> str:
        return "program-" + slug

_REPORT_EVERY = 300.0     # seconds between repeated reports for the same (slug, socket kind)


class PeerCredError(PermissionError):
    """The process listening on a program socket is not that program's user."""

    def __init__(self, message: str, *, slug: str = "", kind: str = "", expected: int | None = None,
                 actual: int | None = None):
        super().__init__(message)
        self.slug = slug
        self.kind = kind
        self.expected = expected
        self.actual = actual


def supported() -> bool:
    return hasattr(socket, "SO_PEERCRED") or sys.platform == "darwin"


def peer_uid(sock: socket.socket) -> int | None:
    """uid of the process that listens on the other end of a connected unix socket; None when
    the platform cannot tell."""
    if hasattr(socket, "SO_PEERCRED"):                       # Linux: struct ucred {pid, uid, gid}
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
        return uid
    if sys.platform == "darwin":                             # dev machines: struct xucred
        raw = sock.getsockopt(0, 0x001, 76)                  # SOL_LOCAL, LOCAL_PEERCRED
        _version, uid = struct.unpack("=II", raw[:8])
        return uid
    return None


def program_uid(slug: str) -> int:
    """uid of the Linux user that runs the program's desktop and programd. KeyError if there is none."""
    import pwd

    return pwd.getpwnam(_program_user(slug)).pw_uid


class PeerVerifier:
    """Checks connected program sockets. ``expected_uid(slug) -> int`` is resolved on every
    connection (a program that is deleted and re-created gets a new uid). ``on_mismatch(info)`` is
    called (rate limited per slug and socket kind) so the application can audit the event."""

    def __init__(self, expected_uid: Callable[[str], int] | None = None, *, enabled: bool = True,
                 read_uid: Callable[[socket.socket], int | None] = peer_uid,
                 on_mismatch: Callable[[dict], None] | None = None, clock=time.monotonic):
        self.expected_uid = expected_uid or program_uid
        self.enabled = bool(enabled)
        self.read_uid = read_uid
        self.on_mismatch = on_mismatch
        self._clock = clock
        self._reported: dict[tuple[str, str], float] = {}

    def check(self, sock, slug: str, kind: str) -> None:
        """Raise PeerCredError unless the peer of ``sock`` is the program's own user."""
        if not self.enabled:
            return
        if sock is None:
            raise PeerCredError(f"{kind} socket of {slug}: no socket to verify", slug=slug, kind=kind)
        try:
            actual = self.read_uid(sock)
        except OSError as exc:
            raise PeerCredError(f"{kind} socket of {slug}: cannot read peer credentials ({exc})",
                                slug=slug, kind=kind)
        if actual is None:
            return      # platform without peer credentials (never the Linux target)
        try:
            expected = int(self.expected_uid(slug))
        except (KeyError, ValueError, TypeError, OSError) as exc:
            self._report(slug, kind, None, actual)
            raise PeerCredError(
                f"{kind} socket of {slug}: the program's user cannot be resolved ({exc.__class__.__name__})",
                slug=slug, kind=kind, actual=actual)
        if actual != expected:
            self._report(slug, kind, expected, actual)
            raise PeerCredError(
                f"{kind} socket of {slug} is served by uid {actual}, expected uid {expected}",
                slug=slug, kind=kind, expected=expected, actual=actual)

    def _report(self, slug: str, kind: str, expected: int | None, actual: int | None) -> None:
        now = self._clock()
        key = (slug, kind)
        last = self._reported.get(key)
        if last is not None and now - last < _REPORT_EVERY:
            return
        if len(self._reported) > 1000:
            self._reported.clear()
        self._reported[key] = now
        log.error("SECURITY: %s socket of program %s is served by uid %s (expected %s); connection refused",
                  kind, slug, actual, expected)
        if self.on_mismatch is not None:
            try:
                self.on_mismatch({"slug": slug, "socket": kind, "expected_uid": expected, "peer_uid": actual})
            except Exception:
                log.exception("peer mismatch callback failed")
