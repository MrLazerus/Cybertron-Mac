"""A simulated computer with a GPU, for ``CYBERTRON_FAKE_GPU=1`` and the tests (SPEC section 14).

It speaks the real interface over a real socket, with files in a temporary folder, so the server uses the same code as
in production. Nothing is installed and no GPU is used. It is never started on an installed Cybertron.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError

from .serialize import now_iso

_ITEMS = [{"name": "runtime", "title": "Simulated training tools", "version": "0", "size_mb": 100}]
_MODELS = [{"name": "sim-1b-4bit", "title": "Simulated 1B, 4-bit", "billions": 1, "bits": 4, "size_mb": 600, "license": "none",
            "installed": True},
           {"name": "sim-3b-4bit", "title": "Simulated 3B, 4-bit", "billions": 3, "bits": 4, "size_mb": 1700, "license": "none",
            "installed": False}]


class Simulation:
    """``backend``: the FakeBackend of gridctl. ``step``: seconds between two steps of whatever runs."""

    def __init__(self, backend: Any, step: float = 1.0):
        self.backend, self.step = backend, step
        self.folder = Path(tempfile.mkdtemp(prefix="ct-gpu-", dir="/tmp"))      # a socket needs a short path
        self.nonce = secrets.token_hex(16)
        self.session = "s-" + secrets.token_hex(8)
        self.helper = True              # False: the helper has stopped
        self.deaf = False               # True: questions are not answered
        self.state, self.halted = "on", False
        self.ended = ""                 # why it is off, as the helper tells it: "owner", "failed"
        self.checked = now_iso()
        self.offer = {
            "format": 1, "host_version": "0.0.1", "verbs": list(hostgpu.REQUESTS), "backend": "mac-mlx", "released": True,
            "device": {"name": "Simulated chip", "memory_gb": 32, "gpu_cores": 16}, "install": _ITEMS,
            "converter": [{"name": "converter", "title": "Simulated converter", "version": "0", "size_mb": 50}],
            "models": [dict(model) for model in _MODELS], "installed": False, "converter_installed": False, "situation": "ready"}
        self.key: bytes | None = None
        self.jobs: list[dict] = []
        self.datasets: dict[str, dict] = {}         # "<program>/<name>" -> {"data", "size", "sha256"}
        self.results: dict[str, list[dict]] = {}
        self.files: dict[str, bytes] = {}           # "<program>/<result>/<file>"
        self.created: dict[str, str] = {}           # program -> when the one was made that these belong to
        self.verbs: list[dict] = []                 # what arrived, for tests
        self._server: asyncio.Server | None = None
        self._tasks: list[asyncio.Task] = []
        self._writers: set[asyncio.StreamWriter] = set()
        self._stop_setup = False

    # -- files and requests -----------------------------------------------------------------------
    async def start(self) -> None:
        os.chmod(self.folder, 0o750)
        (self.folder / "link").mkdir(mode=0o710)
        self.backend.cut_gpu = self.cut
        self.publish()
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._requests()), loop.create_task(self._work())]

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self.cut()
        shutil.rmtree(self.folder, ignore_errors=True)

    def write(self, name: str, data: dict | str) -> None:
        text = data if isinstance(data, str) else json.dumps(data)
        new = self.folder / (".%s.new" % name)
        new.write_text(text, encoding="utf-8")
        os.chmod(new, 0o640)
        os.replace(new, self.folder / name)

    def publish(self) -> None:
        self.offer["situation"] = "halted" if self.halted else self.offer["situation"] if self.offer["situation"] != "halted" else "ready"
        self.write("offer.json", self.offer)
        self.beat()

    def beat(self) -> None:
        self.write("beside.json", {"nonce": self.nonce, "free_gb": 200, "memory_in_use_gb": 12, "helper": True, "ended": self.ended})

    def progress(self, request: str, phase: str, done: int = 0, total: int = 0, failure: str = "") -> None:
        self.write("progress.json", {"phase": phase, "done": done, "total": total, "failure": failure, "detail": "", "request": request})

    async def _requests(self) -> None:
        beat = 0.0
        while True:
            if self.helper:
                if time.monotonic() - beat > 10:
                    beat = time.monotonic()
                    self.beat()
                while self.backend.gpu_requests:
                    await self.take(self.backend.gpu_requests.pop(0))
            await asyncio.sleep(min(self.step, 0.25))

    async def take(self, line: str) -> None:
        verb, words = hostgpu.parse_request(line)
        if verb == "off":
            self.cut()
            return self.spend()
        request = words[0]
        if words[1] != self.nonce:
            return self.progress(request, "failed", failure="changed")
        self.spend()
        self._stop_setup = False
        if verb == "on":
            if words[2] != hostgpu.sha256((self.folder / "offer.json").read_bytes()):
                return self.progress(request, "failed", failure="changed")
            if not self.offer["installed"]:
                for done in range(0, 101, 20):
                    if not await self._stage(request, "downloading", done, 100):
                        return None
                await self._stage(request, "installing")
                self.offer["installed"] = True
            await self._stage(request, "testing", 1, 3)
            if await self._stage(request, "starting"):
                if self.backend.sudo_programs():
                    return self.progress(request, "failed", failure="sudo")
                await self.connect()
        elif verb == "test":
            await self._stage(request, "testing", 1, 3)
        elif verb in ("model-add", "model-remove"):
            await self._stage(request, "downloading" if verb == "model-add" else "removing", 1, 2)
            for model in self.offer["models"]:
                if model["name"] == words[2]:
                    model["installed"] = verb == "model-add"
        elif verb == "converter-add":
            await self._stage(request, "downloading", 25, 50)
            self.offer["converter_installed"] = True
        elif verb == "remove-install":
            await self._stage(request, "removing")
            self.offer.update(installed=False, converter_installed=False)
        elif verb == "clear-halt":
            self.halted = False
        elif verb == "host-update":
            await self._stage(request, "updating")
        self.publish()
        return self.progress(request, "done")

    def spend(self) -> None:
        """Each nonce works once, also for "off"."""
        self.nonce = secrets.token_hex(16)
        self.beat()

    async def _stage(self, request: str, phase: str, done: int = 0, total: int = 0) -> bool:
        """False: the owner has turned it off meanwhile."""
        self.progress(request, phase, done, total)
        await asyncio.sleep(self.step)
        if any(line.startswith("off ") for line in self.backend.gpu_requests):
            self.progress(request, "stopped")
            return False
        return True

    # -- connection -------------------------------------------------------------------------------
    async def connect(self, key: bytes | None = None) -> None:
        self.cut()
        self.key, self.state, self.ended = key or secrets.token_bytes(32), "on", ""
        path = self.folder / "link" / "link.sock"
        self._server = await asyncio.start_unix_server(self._serve, str(path), limit=hostgpu.HEAD_BYTES + 1)
        self.write("key", self.key.hex() + "\n")
        self.backend.gpu_on = True

    def cut(self) -> None:
        self.key, self.backend.gpu_on = None, False
        for name in ("key", "link/link.sock"):
            (self.folder / name).unlink(missing_ok=True)
        if self._server is not None:
            self._server.close()
            self._server = None
        for writer in list(self._writers):
            writer.close()
        for job in self.jobs:
            if job["state"] not in hostgpu.JOB_ENDED:
                job.update(state="cancelled", error="Use GPU was turned off.", finished_at=now_iso())

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            own = secrets.token_hex(hostgpu.NONCE_BYTES)
            writer.write(hostgpu.canonical({"hello": hostgpu.INTERFACE, "version": hostgpu.VERSION, "nonce": own}) + b"\n")
            hello = json.loads(await reader.readuntil(b"\n"))
            key = self.key
            if key is None or not hostgpu.same(hello["mac"], hostgpu.hello_mac(key, "server", own, hello["nonce"])):
                return
            writer.write(hostgpu.canonical({"mac": hostgpu.hello_mac(key, "host", own, hello["nonce"])}) + b"\n")
            seal = hostgpu.Seal(key, "host", own, hello["nonce"])
            while True:
                head = hostgpu.parse_head(await reader.readuntil(b"\n"))
                body = await reader.readexactly(head["size"])
                verb, fields = hostgpu.check_verb(seal.open(head, body))
                self.verbs.append({"verb": verb, **fields})
                if self.deaf:
                    continue
                try:
                    answer, out = self.answer(verb, fields, body)
                except HostGpuError as exc:
                    answer, out = {"ok": False, "error": str(exc), "code": "gpu_limit"}, b""
                writer.write(seal.seal({"ok": True, **answer}, out))
                await writer.drain()
                if verb == "off":
                    self.cut()
                    return
        except (OSError, EOFError, ValueError, KeyError, HostGpuError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    # -- answers ----------------------------------------------------------------------------------
    def handshake(self) -> dict:
        state = "halted" if self.halted else self.state
        tools = [name for name in hostgpu.TOOLS if name != "gpu_convert_gguf" or self.offer["converter_installed"]]
        return hostgpu.handshake(
            state=state, reason={"paused": "The GPU jobs are paused.", "halted": "Use GPU was stopped for safety."}.get(state, ""),
            backend=self.offer["backend"], device=self.offer["device"], capabilities={
                "lora": True, "qlora": True, "evaluate": True, "fuse": True, "quantize": True, "ollama_add": True, "pause_resume": True,
                "gguf": self.offer["converter_installed"]},
            tools=tools, checked={"passed": True, "at": self.checked}, packages={"simulation": "0"}, session=self.session)

    def answer(self, verb: str, f: dict, body: bytes) -> tuple[dict, bytes]:
        if verb == "state":
            return {"handshake": self.handshake(), "jobs": self.jobs, "usage": {
                "gpu_seconds_today": 60 * len(self.jobs), "jobs_today": len(self.jobs), "workspace_bytes": 10 ** 9}}, b""
        if verb == "jobs":
            return {"jobs": self.jobs}, b""
        if verb == "workspace":
            prefix = f["program"] + "/"
            models = [{"id": m["name"], "title": m["title"], "billions": m["billions"], "bits": m["bits"], "fused": False}
                      for m in self.offer["models"] if m["installed"]]
            if self.created.get(f["program"], f["created"]) != f["created"]:
                return {"models": models, "datasets": [], "results": []}, b""
            return {"models": models + [{"id": r["id"], "title": r["id"], "billions": r.get("billions", 1), "bits": r.get("bits", 16),
                                         "fused": r.get("fused", True)}
                                        for r in self.results.get(f["program"], ()) if r["kind"] == "model"],
                    "datasets": [{"id": key[len(prefix):], "lines": d["data"].count(b"\n"), "bytes": d["size"]}
                                 for key, d in self.datasets.items() if key.startswith(prefix) and len(d["data"]) == d["size"]],
                    "results": self.results.get(f["program"], [])}, b""
        if verb in ("job", "cancel"):
            job = next((job for job in self.jobs if job["id"] == f["job"] and job["program"] == f["program"]), None)
            if job is None:
                raise HostGpuError("There is no such job.")
            if verb == "cancel" and job["state"] not in hostgpu.JOB_ENDED:
                job.update(state="cancelled", finished_at=now_iso())
            return {"job": job}, b""
        if verb == "cancel_all":
            for job in self.jobs:
                if job["state"] not in hostgpu.JOB_ENDED and f["program"] in ("", job["program"]):
                    job.update(state="cancelled", finished_at=now_iso())
        elif verb in ("pause", "resume"):
            self.state = "paused" if verb == "pause" else "on"
            for job in self.jobs:
                if job["state"] == ("running" if verb == "pause" else "paused"):
                    job.update(state="paused" if verb == "pause" else "queued")
        elif verb == "audit_tail":
            return {"entries": [{"at": now_iso(), "event": "session", "text": "The simulation was asked for its log."}]}, b""
        elif verb == "put_dataset":
            return self._dataset(f, body), b""
        elif verb == "submit":
            return {"job": self._submit(f)}, b""
        elif verb == "get_artifact":
            data = self.files.get("%s/%s/%s" % (f["program"], f["artifact"], f["file"]))
            if data is None:
                raise HostGpuError("There is no such file.")
            return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}, data[f["offset"]:f["offset"] + hostgpu.CHUNK]
        return {}, b""

    def _check_digest(self, tool: str, arguments: dict, f: dict) -> None:
        if f["digest"] != hostgpu.params_digest(tool, arguments, f["program"], f["created"], self.offer["backend"], self.offer["device"]["name"]):
            raise HostGpuError("This is not what was approved.")

    def _own(self, f: dict) -> None:
        """What a deleted program of this name has left does not belong to the new one."""
        if self.created.get(f["program"], f["created"]) != f["created"]:
            self.results.pop(f["program"], None)
            for store in (self.datasets, self.files):
                for key in [key for key in store if key.startswith(f["program"] + "/")]:
                    del store[key]
        self.created[f["program"]] = f["created"]

    def _dataset(self, f: dict, body: bytes) -> dict:
        self._check_digest("gpu_dataset_upload", {key: f[key] for key in ("name", "size", "sha256")}, f)
        self._own(f)
        entry = self.datasets.setdefault("%s/%s" % (f["program"], f["name"]), {"data": b"", "size": f["size"]})
        entry["data"] = entry["data"][:f["offset"]] + body
        if len(entry["data"]) < f["size"]:
            return {"next": len(entry["data"])}
        if hashlib.sha256(entry["data"]).hexdigest() != f["sha256"]:
            raise HostGpuError("The dataset did not arrive in one piece.")
        return {"dataset": {"id": f["name"], "lines": entry["data"].count(b"\n"), "bytes": f["size"]}}

    def _submit(self, f: dict) -> dict:
        arguments = hostgpu.check_arguments(f["tool"], f["arguments"])
        self._check_digest(f["tool"], arguments, f)
        known = next((job for job in self.jobs if job["approval"] == f["approval"]), None)
        if known is not None:               # as the real service: the same message again gets the same answer
            if known["digest"] != f["digest"]:
                raise HostGpuError("This approval was used before.")
            return known
        self._own(f)
        waiting = [job for job in self.jobs if job["state"] == "queued"]
        job = {"id": "j-" + secrets.token_hex(4), "program": f["program"], "tool": f["tool"], "state": "queued", "place": len(waiting) + 1,
               "step": 0, "steps": arguments.get("iters", 20), "minutes_left": 3, "created_at": now_iso(), "started_at": "", "finished_at": "",
               "model": arguments["model"], "name": arguments.get("name", ""), "unit": arguments.get("unit", ""), "approval": f["approval"], "digest": f["digest"],
               "metrics": {}, "error": "", "paused_reason": "", "resumed_from": "",
               "bits": arguments.get("bits", 16)}
        self.jobs.append(job)
        return job

    async def _work(self) -> None:
        """One job at a time, in twenty steps."""
        while True:
            await asyncio.sleep(self.step)
            if self.key is None or self.state != "on" or self.halted:
                continue
            job = next((j for j in self.jobs if j["state"] == "running"), None) or next((j for j in self.jobs if j["state"] == "queued"), None)
            if job is None:
                continue
            job.update(state="running", place=0, started_at=job["started_at"] or now_iso())
            job["step"] = min(job["steps"], job["step"] + max(1, job["steps"] // 20))
            job["metrics"] = {"train_loss": round(3.0 - 2.0 * job["step"] / job["steps"], 3), "peak_memory_gb": 4.5}
            if job["step"] >= job["steps"]:
                self._finish(job)

    def _finish(self, job: dict) -> None:
        job.update(state="done", finished_at=now_iso(), minutes_left=0)
        kind = {"gpu_lora_train": "adapter", "gpu_fuse": "model", "gpu_quantize": "model", "gpu_convert_gguf": "gguf",
                "gpu_evaluate": "report"}.get(job["tool"])
        if kind is None:
            return
        name = job["name"] or job["id"]
        data = b"simulated result\n"
        self.files["%s/%s/result.bin" % (job["program"], name)] = data
        own = self.results.setdefault(job["program"], [])
        base = next((m for m in (*self.offer["models"], *own) if job["model"] in (m.get("name"), m.get("id"))), {})
        own.append({"id": name, "kind": kind, "model": job["model"], "files": [{"name": "result.bin", "bytes": len(data)}],
                    "billions": base.get("billions", 1), "bits": job["bits"] if job["tool"] == "gpu_quantize" else 16,
                    "fused": job["tool"] == "gpu_fuse" or base.get("fused", False)})
