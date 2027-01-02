"""Adding a model to Ollama, against a stand-in on this computer."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cybertron_common.hostgpu import MB, HostGpuError
from cybertron_hostgpu import models, ollama


class FakeOllama:
    """The four calls of Ollama's HTTP interface that are used, as its documentation describes them."""

    def __init__(self):
        self.models, self.blobs, self.calls = {"llama3:latest": {}}, {}, []
        self.create_answer = (200, {"status": "success"})
        self.slow = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def _answer(self, status, data=None):
                raw = b"" if data is None else json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.calls.append(("GET", self.path))
                self._answer(200, {"models": [{"name": name} for name in outer.models]})

            def do_HEAD(self):
                outer.calls.append(("HEAD", self.path))
                self._answer(200 if self.path.rsplit(":")[-1] in outer.blobs else 404)

            def do_POST(self):
                outer.calls.append(("POST", self.path))
                left, data = int(self.headers["Content-Length"]), bytearray()
                while left:
                    piece = self.rfile.read(min(left, MB))
                    if not piece:
                        return
                    data += piece
                    left -= len(piece)
                    time.sleep(outer.slow)
                if self.path == "/api/create":
                    body = json.loads(data)
                    if outer.create_answer[0] == 200:
                        outer.models[body["model"] + ":latest"] = body["files"]
                    self._answer(*outer.create_answer)
                    return
                name = self.path.rsplit(":")[-1]
                if hashlib.sha256(data).hexdigest() != name:
                    self._answer(400, {"error": "digest mismatch"})
                    return
                outer.blobs[name] = bytes(data)
                self._answer(201)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    one = FakeOllama()
    yield one
    one.close()


@pytest.fixture
def gguf(tmp_path):
    folder = tmp_path / "mine"
    folder.mkdir()
    (folder / "model.gguf").write_bytes(b"GGUF" + b"x" * (2 * MB))
    return folder, models.record(folder, "gguf")["files"]


def test_add(fake, gguf):
    seen = []
    folder, files = gguf
    assert ollama.Ollama(fake.port).add("nova-helper", folder, files, lambda *at: seen.append(at)) == {"name": "nova-helper"}
    assert fake.models["nova-helper:latest"] == {"model.gguf": "sha256:" + files[0]["sha256"]}
    assert fake.blobs[files[0]["sha256"]] == (folder / "model.gguf").read_bytes()
    assert seen[-1] == (files[0]["size"], files[0]["size"]) and len(seen) >= 3


def test_a_file_ollama_has_is_not_sent_again(fake, gguf):
    folder, files = gguf
    fake.blobs[files[0]["sha256"]] = b""
    ollama.Ollama(fake.port).add("two", folder, files)
    assert not [call for call in fake.calls if call[0] == "POST" and "blobs" in call[1]]


def test_an_existing_name_is_never_replaced(fake, gguf):
    fake.models["Mine:latest"] = {}
    for name in ("llama3", "mine"):
        with pytest.raises(HostGpuError, match="already has a model"):
            ollama.Ollama(fake.port).add(name, *gguf)
    assert not [call for call in fake.calls if call[0] == "POST"]


def test_ollama_is_away(free_port, gguf):
    with pytest.raises(HostGpuError) as error:
        ollama.Ollama(free_port()).add("x", *gguf)
    assert str(error.value) == ollama.AWAY


def test_ollama_refuses(fake, gguf):
    fake.create_answer = (400, {"error": "unsupported architecture /private/path"})
    with pytest.raises(HostGpuError) as error:
        ollama.Ollama(fake.port).add("x", *gguf)
    assert str(error.value) == ollama.REFUSED
    fake.create_answer = (200, {"error": "late trouble"})
    with pytest.raises(HostGpuError):
        ollama.Ollama(fake.port).add("x", *gguf)


def test_a_changed_file_does_not_arrive(fake, gguf):
    folder, files = gguf
    data = bytearray((folder / "model.gguf").read_bytes())
    data[-1] ^= 1
    (folder / "model.gguf").write_bytes(data)
    with pytest.raises(HostGpuError):
        ollama.Ollama(fake.port).add("x", folder, files)
    assert not fake.blobs and "x:latest" not in fake.models


def test_stop_while_sending(fake, gguf):
    fake.slow = 1.0
    one, caught = ollama.Ollama(fake.port), []

    def add():
        try:
            one.add("x", *gguf)
        except HostGpuError as error:
            caught.append(str(error))
    thread = threading.Thread(target=add)
    thread.start()
    time.sleep(0.5)
    one.stop()
    thread.join(5)
    assert not thread.is_alive() and caught == [ollama.STOPPED] and "x:latest" not in fake.models


def test_only_this_computer(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "example.org")
    monkeypatch.setenv("http_proxy", "http://example.org:1")
    assert ollama.HOST == "127.0.0.1" and ollama.Ollama()._port == 11434
