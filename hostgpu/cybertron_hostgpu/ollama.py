"""Add a finished model to the Ollama on this computer, through its local HTTP interface.

This runs in the service, outside the protected space, because a job has no network. It talks to 127.0.0.1 and nothing
else: no proxy, no name, no address from a setting. It reads the finished model's files and adds one name; it never
replaces a model that Ollama already has.
"""
from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

from cybertron_common.hostgpu import MB, HostGpuError

from . import datasets

HOST, PORT = "127.0.0.1", 11434
ANSWER_BYTES = 8 * MB
CREATE_SECONDS = 3600

AWAY = "Ollama does not answer on this computer. Start Ollama and try again."
TAKEN = "Ollama already has a model with the name \"%s\". Choose another name."
REFUSED = "Ollama could not add this model. It may be of a kind that Ollama does not know."
STOPPED = "Adding the model was stopped."


class Ollama:
    def __init__(self, port: int = PORT):
        self._port = port
        self._lock = threading.Lock()
        self._open: http.client.HTTPConnection | None = None
        self._stopped = False

    def stop(self) -> None:
        """From another thread: end what is under way."""
        with self._lock:
            self._stopped = True
            if self._open and self._open.sock:
                try:
                    self._open.sock.shutdown(2)
                except OSError:
                    pass

    def _ask(self, method: str, path: str, body=None, headers: dict | None = None, timeout: float = 30) -> tuple:
        """(status, document). HostGpuError when nobody answers."""
        one = http.client.HTTPConnection(HOST, self._port, timeout=timeout)
        with self._lock:
            if self._stopped:
                raise HostGpuError(STOPPED)
            self._open = one
        try:
            one.request(method, path, body=body, headers=headers or {})
            answer = one.getresponse()
            raw = answer.read(ANSWER_BYTES + 1)
        except (OSError, http.client.HTTPException):
            raise HostGpuError(STOPPED if self._stopped else AWAY) from None
        finally:
            with self._lock:
                self._open = None
            one.close()
        try:
            return answer.status, json.loads(raw) if raw and len(raw) <= ANSWER_BYTES else None
        except ValueError:
            return answer.status, None

    def _post(self, path: str, data: dict, timeout: float = 30) -> tuple:
        return self._ask("POST", path, json.dumps(data).encode("utf-8"), {"Content-Type": "application/json"}, timeout)

    def names(self) -> set:
        status, data = self._ask("GET", "/api/tags")
        rows = data.get("models") if isinstance(data, dict) else None
        if status != 200 or not isinstance(rows, list):
            raise HostGpuError(AWAY)
        return {str(row.get("name")).lower() for row in rows if isinstance(row, dict)}

    def has(self, name: str) -> bool:
        """Ollama adds ":latest" to a name without a tag."""
        return not {name, name + ":latest"}.isdisjoint(self.names())

    def add(self, name: str, folder: Path, files: list, progress=lambda done, total: None) -> dict:
        """``files``: [{"name", "size", "sha256"}] of the model's record. {"name": the name in Ollama}"""
        if self.has(name):
            raise HostGpuError(TAKEN % name)
        total, done = sum(entry["size"] for entry in files), 0
        for entry in files:
            blob = "/api/blobs/sha256:" + entry["sha256"]
            if self._ask("HEAD", blob)[0] != 200:
                with datasets.open_plain(folder / entry["name"]) as file:
                    # Ollama checks the SHA-256 of what arrives itself. A file is sent in pieces, never held in memory.
                    status, _ = self._ask("POST", blob, _pieces(file, done, total, progress),
                                          {"Content-Length": str(entry["size"]),
                                           "Content-Type": "application/octet-stream"}, timeout=300)
                if status not in (200, 201):
                    raise HostGpuError(REFUSED)
            done += entry["size"]
            progress(done, total)
        if self.has(name):                  # sending can take minutes, and somebody else may have taken the name
            raise HostGpuError(TAKEN % name)
        status, data = self._post("/api/create", {
            "model": name, "files": {entry["name"]: "sha256:" + entry["sha256"] for entry in files}, "stream": False},
            CREATE_SECONDS)
        if status != 200 or not isinstance(data, dict) or data.get("status") != "success":
            raise HostGpuError(REFUSED)
        return {"name": name}


def _pieces(file, done: int, total: int, progress):
    while piece := file.read(MB):
        yield piece
        done += len(piece)
        progress(done, total)
