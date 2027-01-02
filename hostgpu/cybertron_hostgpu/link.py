"""The socket the control server talks to, through a forward of the launcher's ssh connection.

Signed messages only (``hostgpu.Seal``), one connection at a time: a new one with a valid hello ends the older one.
Whoever connects without the key gets one hello, learns nothing from it and is slowed down.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError

HELLO_SECONDS = 10              # for the whole hello
BODY_SECONDS = 120              # for the rest of a message that has begun
IDLE_SECONDS = 15 * 60
HELLOS = 4                      # connections that may be in their hello at once


def peer_uid(conn: socket.socket) -> int:
    """The account at the other end of a Unix socket; -1 when the system does not say."""
    try:
        if sys.platform == "darwin":
            # SOL_LOCAL, LOCAL_PEERCRED: struct xucred {u_int version; uid_t uid; ...}
            return struct.unpack_from("=II", conn.getsockopt(0, 1, 76))[1]
        return struct.unpack("=iII", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    except (OSError, struct.error, AttributeError):
        return -1


def listen(path: Path) -> socket.socket:
    """A Unix socket that only this account can open."""
    path.unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        sock.bind(str(path))
    except OSError:
        sock.close()
        raise
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    sock.listen(8)
    return sock


class Wire:
    """Lines and bodies of one connection, each with a time limit."""

    def __init__(self, conn: socket.socket):
        self.conn, self._data = conn, b""

    def _more(self, deadline: float) -> None:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.conn.settimeout(left)
        data = self.conn.recv(256 * 1024)
        if not data:
            raise EOFError
        self._data += data

    def line(self, limit: int, seconds: float) -> bytes:
        deadline = time.monotonic() + seconds
        while b"\n" not in self._data:
            if len(self._data) > limit:
                raise HostGpuError("The message is too long.")
            self._more(deadline)
        line, self._data = self._data.split(b"\n", 1)
        if len(line) >= limit:
            raise HostGpuError("The message is too long.")
        return line + b"\n"

    def body(self, size: int, seconds: float = BODY_SECONDS) -> bytes:
        deadline = time.monotonic() + seconds
        while len(self._data) < size:
            self._more(deadline)
        body, self._data = self._data[:size], self._data[size:]
        return body

    def send(self, data: bytes) -> None:
        self.conn.settimeout(BODY_SECONDS)
        self.conn.sendall(data)


Answer = Callable[[str, dict, bytes], "tuple[dict, bytes, Callable[[], None] | None]"]


class LinkServer:
    """``answer(verb, fields, body)`` gives (content, body, what to do after the answer was sent)."""

    def __init__(self, path: Path, answer: Answer, *, on_hello: Callable[[], None], on_heard: Callable[[], None],
                 on_refused: Callable[[str], None], uid: int | None = None):
        self.path, self._answer = path, answer
        self._on_hello, self._on_heard, self._on_refused = on_hello, on_heard, on_refused
        self._uid = os.getuid() if uid is None else uid
        self._lock = threading.Lock()
        self._key: bytes | None = None
        self._active: socket.socket | None = None
        self._hellos = threading.BoundedSemaphore(HELLOS)
        self._failures = 0
        self._ended = False
        self._sock = listen(path)
        threading.Thread(target=self._accept, name="gpu-link", daemon=True).start()

    def open(self, key: bytes) -> None:
        """Take this key from now on. A connection with the old one ends."""
        with self._lock:
            self._key = key
            self._failures = 0
            active, self._active = self._active, None
        _close(active)

    def forget(self) -> None:
        """The key is dead at once. A connection that is open can send the answer it is working on, and no more."""
        with self._lock:
            self._key = None

    def drop(self) -> None:
        with self._lock:
            self._key = None
            active, self._active = self._active, None
        _close(active)

    def connected(self) -> bool:
        with self._lock:
            return self._active is not None

    def close(self) -> None:
        self._ended = True
        self.drop()
        _close(self._sock)
        self.path.unlink(missing_ok=True)

    def _accept(self) -> None:
        while not self._ended:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                if self._ended:
                    return
                time.sleep(0.2)
                continue
            if peer_uid(conn) != self._uid:
                _close(conn)
                self._on_refused("Another account of this computer tried to connect.")
                continue
            if self._failures:
                time.sleep(min(5.0, 0.05 * 2 ** min(self._failures, 7)))
            if not self._hellos.acquire(blocking=False):
                _close(conn)
                continue
            threading.Thread(target=self._serve, args=(conn,), name="gpu-link-connection", daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        wire, seal, refused = Wire(conn), None, ""
        try:
            try:
                seal = self._hello(wire)
            finally:
                self._hellos.release()
            if seal is None:
                refused = "A connection without the right key was refused."
            else:
                self._on_hello()
                self._talk(wire, seal)
        except HostGpuError as error:
            refused = str(error)
        except (OSError, EOFError, ValueError):
            pass                            # it went away
        finally:
            with self._lock:
                if self._active is conn:
                    self._active = None
                if refused:
                    self._failures += 1
            _close(conn)
            if refused:
                self._on_refused(refused)

    def _hello(self, wire: Wire) -> hostgpu.Seal | None:
        with self._lock:
            key = self._key
        if key is None:
            raise EOFError                  # closed: not even a hello
        own = secrets.token_hex(hostgpu.NONCE_BYTES)
        wire.send(hostgpu.canonical({"hello": hostgpu.INTERFACE, "version": hostgpu.VERSION, "nonce": own}) + b"\n")
        data = json.loads(wire.line(1024, HELLO_SECONDS))
        if not isinstance(data, dict) or set(data) != {"nonce", "mac"} or not hostgpu.HEX64.fullmatch(str(data["nonce"])):
            return None
        other = data["nonce"]
        if other == own or not hostgpu.same(data["mac"], hostgpu.hello_mac(key, "server", own, other)):
            return None
        with self._lock:
            if self._key != key:            # a relink or an off in the meantime
                raise EOFError
            older, self._active = self._active, wire.conn
            self._failures = 0
        _close(older)
        wire.send(hostgpu.canonical({"mac": hostgpu.hello_mac(key, "host", own, other)}) + b"\n")
        return hostgpu.Seal(key, "host", own, other)

    def _talk(self, wire: Wire, seal: hostgpu.Seal) -> None:
        while True:
            head = hostgpu.parse_head(wire.line(hostgpu.HEAD_BYTES + 1, IDLE_SECONDS))
            body = wire.body(head["size"]) if head["size"] else b""
            content = seal.open(head, body)         # a wrong signature or counter ends the connection
            with self._lock:
                if self._active is not wire.conn or self._key is None:
                    return                          # a newer connection, or an off
            self._on_heard()
            try:
                verb, fields = hostgpu.check_verb(content)
            except HostGpuError as error:
                self._on_refused("A message that is not on the list was refused.")
                wire.send(seal.seal({"ok": False, "error": str(error), "code": "unknown"}))
                continue
            answer, out, then = self._answer(verb, fields, body)
            try:
                wire.send(seal.seal(answer, out))
            finally:
                if then:
                    then()


def _close(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()
