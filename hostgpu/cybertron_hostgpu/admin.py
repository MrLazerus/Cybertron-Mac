"""The socket of the launcher: never forwarded, for this account only.

One question per connection, one line of JSON. The answer is any number of ``{"progress": {...}}`` lines and then one
with ``"ok"``. Only from here can the service be opened for the programs; the link has no word for that.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable

from cybertron_common.hostgpu import HostGpuError

from .link import Wire, _close, listen, peer_uid

QUESTIONS = ("status", "test", "ready", "accept", "hello", "pause", "resume", "off", "stop-all")
Say = Callable[[dict], None]


class AdminServer:
    """``ask(question, fields, say)`` gives the content of the answer."""

    def __init__(self, path: Path, ask: Callable[[str, dict, Say], dict], uid: int | None = None):
        self.path, self._ask, self._ended = path, ask, False
        self._uid = os.getuid() if uid is None else uid
        self._sock = listen(path)
        threading.Thread(target=self._accept, name="gpu-admin", daemon=True).start()

    def close(self) -> None:
        self._ended = True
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
                continue
            threading.Thread(target=self._serve, args=(conn,), name="gpu-admin-question", daemon=True).start()

    def _serve(self, conn) -> None:
        wire = Wire(conn)

        def say(data: dict) -> None:
            try:
                wire.send(json.dumps(data).encode() + b"\n")
            except OSError:
                pass                        # the launcher went away; what it asked for still goes on

        try:
            data = json.loads(wire.line(8192, 10))
            question = data.pop("ask", "") if isinstance(data, dict) else ""
            if question not in QUESTIONS:
                raise HostGpuError("There is no such question.")
            say({"ok": True, **self._ask(question, data, lambda progress: say({"progress": progress}))})
        except HostGpuError as error:
            say({"ok": False, "error": str(error), "code": getattr(error, "code", "other")})
        except (OSError, EOFError, ValueError):
            pass
        finally:
            _close(conn)
