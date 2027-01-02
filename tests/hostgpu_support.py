"""A GPU backend that trains nothing, and a service around it, for the tests of hostgpu/.

Sockets have short paths (macOS allows 104 bytes), so everything is in a folder of its own directly below /tmp.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError
from cybertron_hostgpu.backends.base import Backend, Handle, Places
from cybertron_hostgpu.conformance import CREATED, PROGRAM, LinkClient, approved
from cybertron_hostgpu.service import Service

LORA = hostgpu.check_arguments("gpu_lora_train", {"model": "tiny", "dataset": "data", "name": "result", "iters": 50})
GB = hostgpu.GB


class FakeHandle(Handle):
    def __init__(self, backend: "FakeBackend", job: dict, on_progress):
        self.backend, self.job, self._over = backend, job, threading.Event()
        self._outcome: dict | None = None
        self._want = ""
        self._process = None
        if backend.hangs:
            # A real process in a group of its own, whose command line names us as the real runner's does.
            self._process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)", "cybertron_hostgpu"],
                                             start_new_session=True)
            self.group = self._process.pid
        threading.Thread(target=self._train, args=(on_progress,), daemon=True).start()

    def _train(self, on_progress) -> None:
        kind, steps = self.job["arguments"]["name"].split("-")[0], self.job["arguments"].get("iters", 1)
        step = self.job["finished_steps"]
        while not self._want and step < steps:
            step += 1
            on_progress({"step": step, "steps": steps, "minutes_left": 1, "metrics": {"train_loss": 1.0 / step}})
            if kind == "memory":
                self._end("failed", step, "Stopped: the job used more memory than it is allowed (19 GB).")
                return
            time.sleep(0.005 if kind == "quick" else 0.02)
        if self.backend.hangs:
            return
        self._end({"pause": "paused", "stop": "cancelled"}.get(self._want, "done"), step)

    def _end(self, word: str, step: int, error: str = "") -> None:
        if word == "done":
            folder = self.backend.places.outputs / self.job["owner"] / self.job["arguments"]["name"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "adapters.safetensors").write_bytes(b"w" * 3000)
        self._outcome = {"state": word, "error": error, "finished_steps": step, "result": "",
                         "metrics": {"peak_memory_gb": 3.5}}
        self._over.set()

    def pause(self) -> None:
        self._want = "pause"
        self._over.wait(600 if self.backend.hangs else 5)

    def stop(self) -> None:
        self._want = "stop"
        self._over.wait(600 if self.backend.hangs else 5)

    def wait(self, timeout=None):
        if self.backend.hangs:
            self._over.wait()               # never comes back, whatever was asked
        self._over.wait(timeout)
        return self._outcome


class FakeBackend(Backend):
    name = "mac-mlx"

    def __init__(self, places: Places):
        super().__init__(places)
        self.hangs = False
        self.self_test_text = ""
        self.preflight_passes = True
        self.print = "fp-1"
        self.started: list[dict] = []
        self.device = "Apple M2 Pro"

    def detect(self):
        return {"name": self.device, "memory_gb": 32, "gpu_cores": 19, "usable": True, "reason": ""}

    def capabilities(self):
        return {"lora": True, "qlora": True, "pause_resume": True}

    def tools(self):
        return ["gpu_lora_train", "gpu_dataset_upload", "gpu_artifact_fetch"]

    def packages(self):
        return {"trainer": "1.0"}

    def fingerprint(self):
        return self.print

    def self_test(self):
        return self.self_test_text

    def preflight(self, progress):
        progress(1, 2, "The GPU works")
        good = self.preflight_passes
        return {"passed": good, "failure": "" if good else "memory", "gpu_seconds": 2, "steps": [
            {"name": "gpu", "ok": True, "text": "The GPU works.", "detail": ""},
            {"name": "time guard", "ok": good, "text": "Jobs are stopped in time." if good else "The guard did not work.",
             "detail": "/Users/somebody/secret/file"}]}

    def import_dataset(self, path, name, owner=""):
        data = path.read_bytes()
        if b"bad" in data:
            raise HostGpuError("Line 1 of %s is not an example." % path)
        target = self.places.datasets / owner / (name + ".jsonl")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, target)
        return {"id": name, "lines": data.count(b"\n"), "bytes": len(data)}

    def models(self, owner=""):
        return [{"id": "tiny", "title": "Tiny", "billions": 1, "bits": 4, "fused": False, "path": "/private/x"}]

    def datasets(self, owner):
        return [{"id": path.stem, "lines": path.read_bytes().count(b"\n"), "bytes": path.stat().st_size}
                for path in sorted((self.places.datasets / owner).glob("*.jsonl"))]

    def results(self, owner):
        return [{"id": folder.name, "kind": "adapter", "model": "tiny", "files": [
            {"name": file.name, "bytes": file.stat().st_size} for file in sorted(folder.iterdir())]}
            for folder in sorted((self.places.outputs / owner).glob("*"))]

    def artifact(self, owner, result, file):
        path = self.places.outputs / owner / result / file
        if not path.is_file():
            raise HostGpuError("There is no such file.")
        return path

    def check(self, job):
        if job["arguments"]["model"] in ("pickle", "code"):
            raise HostGpuError("This model has files that could run code.")

    def start(self, job, folder, on_progress):
        self.started.append(dict(job))
        return FakeHandle(self, job, on_progress)

    def conformance_job(self, kind, owner):
        model = kind if kind in ("pickle", "code") else "tiny"
        return "gpu_lora_train", dict(LORA, model=model, name="%s-%d" % (kind, time.monotonic_ns()), iters=5000 if kind == "long" else 5)

    def conformance_sandbox(self):
        return True


class Clock:
    """time.time() that a test can push forward."""

    def __init__(self):
        self.ahead = 0.0

    def __call__(self) -> float:
        return time.time() + self.ahead


class Rig:
    """A service with everything around it replaced, in a folder that goes away with the test."""

    def __init__(self, test, backend=FakeBackend):
        root = Path(tempfile.mkdtemp(prefix="ckg-", dir="/tmp")).resolve()
        test.addCleanup(shutil.rmtree, root, True)
        self.test, self.places, self.clock = test, Places(root / "gpu"), Clock()
        self.places.home.mkdir()
        self.witnessed: list[str] = []
        self.notified: list[str] = []
        self.pressure = 1
        self.make = backend
        self.start()

    def start(self, **settings) -> Service:
        self.backend = self.make(self.places)
        for key, value in settings.items():
            setattr(self.backend, key, value)
        self.service = Service(self.places, self.backend, now=self.clock, witness=self.witnessed.append,
                               notifier=lambda key: not self.notified.append(key), pressure=lambda: self.pressure,
                               user="somebody", ticks=5)
        self.test.addCleanup(self._end, self.service)
        return self.service

    @staticmethod
    def _end(service: Service) -> None:
        handle = service._run.handle if service._run else None
        service.off("test")
        if handle and getattr(handle, "_process", None):
            handle._process.kill()
            handle._process.wait()

    def connect(self) -> LinkClient:
        """Tested, opened and with a control server."""
        self.test.assertTrue(self.service.ready(lambda *_: None)["passed"])
        self.key = self.service.accept("page")
        self.client = LinkClient(self.service.link.path, self.key)
        self.test.addCleanup(self.client.close)
        self.test.assertTrue(self.service.wait_hello(5))
        return self.client

    def again(self) -> LinkClient:
        client = LinkClient(self.service.link.path, self.key)
        self.test.addCleanup(client.close)
        return client

    def submit(self, name: str = "", iters: int = 5000, **more) -> dict:
        arguments = dict(LORA, name=name or "long-%d" % time.monotonic_ns(), iters=iters)
        return self.client.ask("submit", tool="gpu_lora_train", arguments=arguments,
                               **{**approved(self.service, "gpu_lora_train", arguments), **more})

    def job(self, job_id: str) -> dict:
        return self.client.ask("job", program=PROGRAM, job=job_id)["job"]

    def until(self, job_id: str, *states: str) -> dict:
        end = time.monotonic() + 20
        while True:
            job = self.service.book.public(self.service.book.find(job_id))
            if job["state"] in states:
                return job
            self.test.assertLess(time.monotonic(), end, job)
            time.sleep(0.02)

    def events(self) -> list[str]:
        return [entry["event"] for entry in self.service.audit.entries()]


__all__ = ["CREATED", "PROGRAM", "LORA", "GB", "FakeBackend", "LinkClient", "Rig", "approved"]
