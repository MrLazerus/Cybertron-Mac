"""The backend for Windows with an NVIDIA card (Preview): PyTorch in a WSL distribution of its own.

Files, names and the life of a job are the same on every computer, so they come from the Mac backend. Different are:
the computer, the protected space (sandbox_linux.py), the engine and its guard (runner_cuda.py), and the test.
NOT YET RUN ON WINDOWS OR WITH A CARD.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError

from .. import detect, models, preflight, runner, runner_cuda, sandbox, sandbox_linux, watchdog
from ..preflight import Failed
from .base import JobProgress, Places, Progress
from .mac_mlx import _RESULTS, SELF_TEST_COUNTS, JobHandle, MacMlxBackend

PACKAGES = ("torch", "transformers", "peft", "bitsandbytes", "safetensors")
NEEDS_TOOLS = "The training tools are not installed on this computer yet."


def installed() -> dict:
    """{package: version} of what is there."""
    found = {}
    for name in PACKAGES:
        try:
            found[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            pass
    return found


class WindowsCudaBackend(MacMlxBackend):
    name = "windows-cuda-wsl"

    def __init__(self, places: Places):
        super().__init__(places)
        self._card: detect.Card | None = None

    # -- this computer -------------------------------------------------------------------------------

    def _make(self, own, job, module, *words, reads=()) -> list:
        return sandbox_linux.command(own, job, module, *words, reads=reads, card=self._card.index if self._card else 0)

    def _used(self) -> int:
        return runner_cuda.card_used_mb(self._card.index if self._card else 0)

    def detect(self) -> dict:
        self._card = detect.best(detect.nvidia_cards())
        found = {"name": self._card.name if self._card else "", "memory_gb": self._card.memory_gb if self._card else 0,
                 "gpu_cores": 0, "usable": False}
        if detect.system() != "windows":
            return {**found, "reason": detect.TEXTS["linux"]}
        if self._card is None:
            return {**found, "reason": detect.TEXTS["driver"]}
        if self._card.memory_gb < hostgpu.MIN_MEMORY_GB:
            return {**found, "reason": detect.TEXTS["memory"]}
        if not self._ready():
            return {**found, "reason": NEEDS_TOOLS}
        return {**found, "usable": True, "reason": ""}

    def _ready(self) -> bool:
        return set(installed()) == set(PACKAGES)

    def capabilities(self) -> dict:
        # Ollama runs on Windows, and nothing in this distribution may reach Windows.
        return {**super().capabilities(), "ollama_add": False}

    def tools(self) -> list:
        return [name for name in super().tools() if name != "gpu_ollama_add"]

    def packages(self) -> dict:
        return {"python": platform.python_version(), **installed()}

    def fingerprint(self) -> str:
        """Also the driver and the kernel: both come from Windows and change without us."""
        if self._card is None:
            self._card = detect.best(detect.nvidia_cards())
        rules = hashlib.sha256(Path(sandbox_linux.__file__).read_bytes()).hexdigest()[:12]
        return " ".join([self.name, platform.release(), self._card.driver if self._card else "", rules,
                         *("%s=%s" % item for item in sorted(self.packages().items()))])

    def self_test(self) -> str:
        try:
            report = sandbox_linux.self_test(self._own(), self.places.home, make=self._make, **self._doors())
        except sandbox.SandboxError as error:
            report = sandbox_linux.Report((), str(error))
        self._tested = time.monotonic() if report.passed else 0.0
        if report.passed:
            return ""
        print(report.detail(), file=sys.stderr)
        return report.text()

    def preflight(self, progress: Progress) -> dict:
        found = self.detect()
        bench = preflight.Bench(own=self._own(), home=self.places.home, detect=lambda: found, make=self._make,
                                packages=PACKAGES, share=(self.places.share / "cybertron_hostgpu",), **self._doors())
        return _preflight(bench, self._used, progress)

    # -- jobs ------------------------------------------------------------------------------------------

    def _job(self, handle: JobHandle, job: dict, folder: Path, on_progress: JobProgress) -> dict:
        """As on a Mac, step by step, with the Part of runner_cuda.py."""
        tool, arguments, owner = job["tool"], job["arguments"], job["owner"]
        train = tool == "gpu_lora_train"
        if time.monotonic() - self._tested > SELF_TEST_COUNTS or not self._tested:
            problem = self.self_test()
            if problem:
                raise HostGpuError(problem)
        resume = train and job["resume"]
        runner.clear(folder, keep_saves=resume)
        newest = runner.saves(folder)[:1] if resume else []
        base, save = newest[0] if newest else (0, None)
        handle.check()
        model, about = self._find(owner, arguments["model"], "model")
        models.verify(model)
        reads, adapter = [model], None
        if arguments.get("adapter"):
            adapter, _ = self._find(owner, arguments["adapter"], "adapter")
            models.verify(adapter)
            reads.append(adapter)
        if tool == "gpu_convert_gguf":
            reads.append(self._converter())
        handle.check()
        self._copy_data(job, folder)
        part = runner_cuda.Part(
            self._own(), folder, runner.describe(
                tool, arguments, model=str(model.resolve()), adapter=str(adapter.resolve()) if adapter else "",
                converter=str(self._converter().resolve()) if tool == "gpu_convert_gguf" else "", base=base,
                resume=str(save.relative_to(folder)) if save else "", has_test=bool(arguments.get("test_dataset")),
                memory_gb=self._lowered.get(arguments.get("name"), job["memory_gb"])),
            seconds=job["seconds"], reads=tuple(reads), on_progress=on_progress, every=self.watch_every,
            make=self._make, used=self._used)
        handle.runs(part.end, part)
        worked, reason, metrics = part.run()
        steps = runner.saves(folder)[:1] if train else []
        answer = {"state": "failed", "error": reason, "metrics": metrics, "result": "",
                  "finished_steps": steps[0][0] if steps else 0}
        if not worked:
            if not handle.want and part.log:
                print("gpu job: %s\n%s" % (reason, part.log), file=sys.stderr)
            return answer
        name = arguments.get("name") or job["id"]
        more = {}
        if _RESULTS[tool] == "model":
            # Counted from the source: bitsandbytes packs its weights in a way models.py does not count.
            more = {"fused": tool == "gpu_fuse" or about["fused"], "more": {"billions": about["billions"]}}
        self._keep(folder / "out", self._place(self.places.outputs, owner, name), _RESULTS[tool],
                   model=arguments["model"], **more)
        runner.clear(folder, keep_saves=False)
        return {**answer, "state": "done", "error": "", "result": name,
                "finished_steps": arguments["iters"] if train else 0}

    def leftover(self) -> list:
        """Runners whose job folder is one of ours."""
        mark = b"cybertron_hostgpu.runner_cuda\0%s/" % os.fsencode(self.places.jobs.resolve())
        groups = set()
        for entry in Path("/proc").glob("[0-9]*"):
            try:
                if entry.stat().st_uid == os.getuid() and mark in (entry / "cmdline").read_bytes():
                    groups.add(os.getpgid(int(entry.name)))
            except OSError:
                continue
        return sorted(group for group in groups if group > 1)

    def conformance_sandbox(self) -> bool:
        """Without the filter and with the network of the computer, the self-test has to fail."""
        def open_network(own, job, module, *words, reads=()):
            line = [word for word in self._make(own, job, module, *words, reads=reads) if word != "--unshare-net"]
            return [word.replace("sandbox_linux.seal();", "") for word in line]
        report = sandbox_linux.self_test(self._own(), self.places.home, make=open_network)
        return not report.passed and "tcp" in report.failed()


# -- the test before it is turned on ----------------------------------------------------------------------------
# The same nine steps as on a Mac. What does not depend on the computer comes from preflight.py.

def _computer(bench, used) -> str:
    found = bench.detect()
    if not found["usable"]:
        raise Failed("other", "", found["reason"])
    return "%s, %d GB" % (found["name"], found["memory_gb"])


def _network(bench, used) -> str:
    bench.report = sandbox_linux.self_test(bench.own, bench.home, key=bench.key, sockets=bench.sockets, make=bench.make)
    if bench.report.problem or {"works", *sandbox_linux.NETWORK_CHECKS}.intersection(bench.report.failed()):
        raise Failed("sandbox", bench.report.detail())
    return ""


def _card(bench, used) -> str:
    folder = preflight._folder(bench, "gpu")
    try:
        done = subprocess.run(bench.make(bench.own, folder, runner_cuda.MODULE, "card"), cwd=folder,
                              env=sandbox.environment(folder), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=300, start_new_session=True)
    except (OSError, sandbox.SandboxError, subprocess.SubprocessError) as error:
        raise Failed("test", "%s: %s" % (type(error).__name__, error)) from None
    answer = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode != 0 or answer != "card ok":
        raise Failed("test", "%s\n%s" % (answer, done.stderr.decode("utf-8", "replace")[-600:]))
    return ""


def _guard(bench, used, kind: str, memory_gb: float, seconds: float, expected: str) -> str:
    part = runner_cuda.Part(bench.own, preflight._folder(bench, kind), runner.describe(kind, {}, memory_gb=memory_gb),
                            seconds=seconds, every=0.5, make=bench.make, used=used)
    worked, reason, _ = part.run()
    detail = "%.2f GB; %s\n%s" % (part.peak_gb, reason or "no reason", part.log)
    if worked or reason != expected:
        raise Failed("test", detail)
    return detail.splitlines()[0]


def _memory(bench, used) -> str:
    return _guard(bench, used, "practice-memory", preflight.MEMORY_GB, 120, watchdog.MEMORY % preflight.MEMORY_GB)


def _time(bench, used) -> str:
    return _guard(bench, used, "practice-time", 4, preflight.SECONDS, watchdog.TIME)


def _practice(bench, used, name: str, base: int = 0, hold: int = 0) -> runner_cuda.Part:
    """preflight._practice() makes the files and the description; what runs them is our own Part."""
    made = preflight._practice(bench, name, base=base, hold=hold)
    return runner_cuda.Part(bench.own, made._folder, made._about, seconds=made._seconds, reads=made._reads,
                            every=made._every, make=bench.make, used=used)


def _training(bench, used) -> str:
    preflight._finished(_practice(bench, used, "once"), bench.folder / "once")
    return "%d steps" % preflight.STEPS


def _pause(bench, used) -> str:
    folder, hold = bench.folder / "twice", preflight.HOLD
    part = _practice(bench, used, "twice", hold=hold)
    part._on_progress = lambda report: part.end() if report.get("step", 0) > hold else None
    worked, reason, _ = part.run()
    newest = runner.saves(folder)
    if worked or reason or not newest or newest[0][0] != hold:
        raise Failed("test", "paused: %s, newest save %s\n%s" % (
            reason or worked, newest[0][0] if newest else "none", part.log))
    preflight._finished(_practice(bench, used, "twice", base=hold), folder)
    return "paused after step %d, ended with step %d" % (hold, preflight.STEPS)


_TEXTS = {name: (title, good, bad) for name, title, good, bad, _, _ in preflight.CHECKS}
# (name, title, the sentence when it passed, the one when it did not, does it use the GPU, the check)
STEPS = (
    ("computer", "Looking at this computer", "This computer can train models.", detect.TEXTS["cannot"], False, _computer),
    ("files", *_TEXTS["files"], False, lambda bench, used: preflight._files(bench)),
    ("network", _TEXTS["network"][0], _TEXTS["network"][1],
     "This computer could not keep a training job off the internet, so Use GPU stays off. Nothing was changed.", False,
     _network),
    ("sandbox", _TEXTS["sandbox"][0], "A training job cannot read your files or start other programs.",
     "This computer could not keep a training job inside its own folder, so Use GPU stays off.", False,
     lambda bench, used: preflight._sandbox(bench)),
    ("gpu", _TEXTS["gpu"][0], _TEXTS["gpu"][1],
     "The training tools could not use the graphics card. Install the newest NVIDIA driver, restart Windows and run the "
     "test again.", True, _card),
    ("memory guard", *_TEXTS["memory guard"], True, _memory),
    ("time guard", *_TEXTS["time guard"], True, _time),
    ("training", *_TEXTS["training"], True, _training),
    ("pause", *_TEXTS["pause"], True, _pause),
)


def _preflight(bench, used, progress: Progress) -> dict:
    """preflight.run() with the steps above. It reads its steps from its own module, so they are lent to it here; the
    service runs one test at a time."""
    def bound(check):
        return lambda own_bench: check(own_bench, used)
    before = preflight.CHECKS
    preflight.CHECKS = tuple((*step[:5], bound(step[5])) for step in STEPS)
    try:
        return preflight.run(bench, progress)
    finally:
        preflight.CHECKS = before
