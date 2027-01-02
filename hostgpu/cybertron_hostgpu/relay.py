"""The way between the programs' distribution and the GPU part's own one on Windows: two ends of one pipe.

    python3 -I relay.py listen  SOCKET      as root beside the control server: makes the socket the server opens
    python3 -I relay.py connect SOCKET      as the GPU part's account: opens the service's socket

The helper on Windows starts both and copies the output of each into the input of the other. So there is no port, no
file that two distributions share, and no name in the network that all distributions have in common; who may use the
link is decided by the owner and mode of a socket file on each side, and the messages are signed end to end as on a Mac
(hostgpu.Seal). Either end stops when its input ends, so without the helper there is no link.

Only Python's own library: the first end is copied alone into the other distribution.

A frame: one letter, the number of the connection (4 bytes), the length (4 bytes), the bytes.
    O  a new connection      D  bytes      E  this side sends no more      C  the connection is over
"""
from __future__ import annotations

import os
import queue
import socket
import struct
import sys
import threading

HEAD = struct.Struct(">cII")
CHUNK = 32 * 1024
CHANNELS = 16                   # connections at once; the service has one at a time, and a few in their hello
WAITING = 256                   # frames that may wait for a reader that is slow
PATIENCE = 20                   # seconds after which a reader that takes nothing loses its connection


class Channel:
    """One connection: a thread reads from it, a thread writes to it, so that a slow one does not hold up the others."""

    def __init__(self, relay: "Relay", number: int, sock: socket.socket):
        self.number, self.sock = number, sock
        self._relay, self._out = relay, queue.Queue(WAITING)
        self._halves = 2
        self._lock = threading.Lock()

    def start(self) -> None:
        for work in (self._read, self._write):
            threading.Thread(target=work, daemon=True).start()

    def put(self, data: bytes | None) -> None:
        """Bytes for the socket; None: no more will come."""
        try:
            self._out.put(data, timeout=PATIENCE)
        except queue.Full:
            self._relay.end(self.number, tell=True)

    def _half(self) -> None:
        with self._lock:
            self._halves -= 1
            over = self._halves == 0
        if over:
            self._relay.end(self.number, tell=False)

    def _read(self) -> None:
        try:
            while data := self.sock.recv(CHUNK):
                self._relay.send(b"D", self.number, data)
            self._relay.send(b"E", self.number)
            self._half()
        except OSError:
            self._relay.end(self.number, tell=True)

    def _write(self) -> None:
        try:
            while (data := self._out.get()) is not None:
                self.sock.sendall(data)
            self.sock.shutdown(socket.SHUT_WR)
            self._half()
        except OSError:
            self._relay.end(self.number, tell=True)

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
        try:
            self._out.put_nowait(None)          # wakes the writer
        except queue.Full:
            pass


class Relay:
    def __init__(self, source, target, opened=None):
        """``opened``: gives the socket for a connection the other end announces; None: this end announces them."""
        self._source, self._target, self._opened = source, target, opened
        self._channels: dict = {}
        self._lock, self._sending = threading.Lock(), threading.Lock()

    def send(self, kind: bytes, number: int, data: bytes = b"") -> None:
        try:
            with self._sending:
                self._target.write(HEAD.pack(kind, number, len(data)) + data)
                self._target.flush()
        except (OSError, ValueError):
            os._exit(1)                         # the other end or the helper is gone: nothing is left to do

    def add(self, number: int, sock: socket.socket) -> bool:
        channel = Channel(self, number, sock)
        with self._lock:
            if len(self._channels) >= CHANNELS or number in self._channels:
                return False
            self._channels[number] = channel
        if self._opened is None:
            self.send(b"O", number)             # before the first byte of it
        channel.start()
        return True

    def end(self, number: int, tell: bool) -> None:
        with self._lock:
            channel = self._channels.pop(number, None)
        if channel:
            channel.close()
            if tell:
                self.send(b"C", number)

    def run(self) -> None:
        """Until the input ends, or something arrives that is not a frame."""
        while len(head := self._source.read(HEAD.size)) == HEAD.size:
            kind, number, size = HEAD.unpack(head)
            if size > CHUNK or (size and kind != b"D"):
                return
            data = self._source.read(size) if size else b""
            if len(data) != size:
                return
            with self._lock:
                channel = self._channels.get(number)
            if kind == b"O" and self._opened and channel is None:
                try:
                    good = self.add(number, self._opened())
                except OSError:
                    good = False
                if not good:
                    self.send(b"C", number)
            elif kind == b"D":
                if channel:
                    channel.put(data)
            elif kind == b"E":
                if channel:
                    channel.put(None)
            elif kind == b"C":
                self.end(number, tell=False)
            else:
                return


def _other(conn: socket.socket) -> int:
    return struct.unpack("=iII", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


def _accept(server: socket.socket, path: str, relay: Relay) -> None:
    number = 0
    while True:
        conn, _ = server.accept()
        # gridctl gives the file to the control server's account; nobody else has business here, not even by mistake.
        if sys.platform == "linux":
            try:
                known = _other(conn) == os.lstat(path).st_uid
            except OSError:
                known = False                   # the file was taken away: the link is being ended
            if not known:
                conn.close()
                continue
        number += 1
        if not relay.add(number, conn):
            conn.close()


def main(words: list) -> int:
    if len(words) != 2 or words[0] not in ("listen", "connect") or not os.path.isabs(words[1]):
        print("usage: relay.py listen|connect SOCKET", file=sys.stderr)
        return 2
    what, path = words
    source, target = sys.stdin.buffer, sys.stdout.buffer
    if what == "listen":
        if os.path.lexists(path):
            os.unlink(path)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        os.umask(0o177)
        server.bind(path)
        server.listen(8)
        relay = Relay(source, target)
        threading.Thread(target=_accept, args=(server, path, relay), daemon=True).start()
    else:
        def opened() -> socket.socket:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            try:
                sock.connect(path)
            except OSError:
                sock.close()
                raise
            sock.settimeout(None)
            return sock
        relay = Relay(source, target, opened)
    relay.run()
    return 0


if __name__ == "__main__":
    code = main(sys.argv[1:])
    sys.stdout.flush()
    os._exit(code)                              # threads that wait for a socket do not keep it alive
