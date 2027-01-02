"""The test of a Mac before Use GPU is turned on: nine short checks, the first that fails ends it.

The result people see is one sentence per step. Everything else goes into ``detail``, which is for the log. The service
adds the tenth step, its own record. The practice run is ten training steps on a tiny made-up model, so nothing is
downloaded for the test.
"""
from __future__ import annotations

import base64
import filecmp
import hashlib
import importlib.metadata
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import datasets, models, runner, sandbox, watchdog

STEPS, HOLD = 10, 4                     # of the practice run; the second one is paused after step HOLD
MEMORY_GB, SECONDS = 0.5, 3             # lowered limits, for the jobs that have to be stopped
PRACTICE_MEMORY_GB, PRACTICE_SECONDS = 8, 300
ALLOWED = (".safetensors", ".json")


class Failed(Exception):
    """(word of hostgpu.FAILURES, detail for the log[, another sentence than the step's own])"""


@dataclass
class Bench:
    """What the backend lends to the test."""
    own: sandbox.Tools
    home: Path                          # $CT_HOME/gpu; the test works in a folder of its own in it
    detect: Callable[[], dict]
    key: Path | None = None
    sockets: tuple = ()
    share: tuple = ()                   # folders that may hold the launcher's copy of this package
    make: Callable = sandbox.command
    packages: tuple = ("mlx", "mlx-lm")
    folder: Path | None = None          # made by run()
    report: sandbox.Report | None = None


def run(bench: Bench, progress: Callable[[int, int, str], None]) -> dict:
    """The answer of Backend.preflight()."""
    steps, failure, seconds = [], "", 0.0
    bench.folder = Path(tempfile.mkdtemp(prefix=".practice-", dir=bench.home))
    try:
        for number, (name, title, good, bad, uses_gpu, check) in enumerate(CHECKS, 1):
            progress(number, len(CHECKS) + 1, title)
            started = time.monotonic()
            try:
                detail, text, ok = check(bench) or "", good, True
            except Failed as error:
                failure, detail = error.args[:2]
                text, ok = error.args[2] if len(error.args) > 2 else bad, False
            except Exception as error:          # a check that breaks has not passed
                failure, detail, text, ok = "other", "%s: %s" % (type(error).__name__, error), bad, False
            if uses_gpu:
                seconds += time.monotonic() - started
            steps.append({"name": name, "ok": ok, "text": text, "detail": detail})
            if not ok:
                break
    finally:
        shutil.rmtree(bench.folder, ignore_errors=True)
    return {"passed": not failure, "failure": failure, "gpu_seconds": round(seconds, 1), "steps": steps}


# -- the checks ---------------------------------------------------------------------------------------

def _mac(bench: Bench) -> str:
    found = bench.detect()
    if not found["usable"]:
        raise Failed("other", "", found["reason"])
    return "%s, %d GB, %d GPU cores" % (found["name"], found["memory_gb"], found["gpu_cores"])


def _files(bench: Bench) -> str:
    """Every installed file is still the one its package was installed with, and our own are the launcher's."""
    count = 0
    for name in bench.packages:
        try:
            importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            raise Failed("mismatch", "%s is not installed" % name) from None
    for dist in importlib.metadata.distributions():
        for file in dist.files or ():
            if file.hash is None or file.hash.mode != "sha256":
                continue                # the list itself, and what Python compiled
            try:
                with open(dist.locate_file(file), "rb") as opened:
                    digest = hashlib.file_digest(opened, "sha256").digest()
            except OSError:
                raise Failed("mismatch", "%s: a file is missing" % dist.name) from None
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii") != file.hash.value.rstrip("="):
                raise Failed("mismatch", "%s: a file was changed" % dist.name)
            count += 1
    here = Path(__file__).resolve().parent
    for copy in bench.share:
        if copy.is_dir() and copy.resolve() != here:
            names = sorted(str(path.relative_to(copy)) for path in copy.rglob("*") if path.suffix in (".py", ".in"))
            _, different, missing = filecmp.cmpfiles(copy, here, names, shallow=False)
            if different or missing:
                raise Failed("mismatch", "Cybertron's own files differ: %s" % ", ".join(different + missing))
    return "%d files" % count


def _network(bench: Bench) -> str:
    bench.report = sandbox.self_test(bench.own, bench.home, key=bench.key, sockets=bench.sockets, make=bench.make)
    if bench.report.problem or {"works", *sandbox.NETWORK_CHECKS}.intersection(bench.report.failed()):
        raise Failed("sandbox", bench.report.detail())
    return ""


def _sandbox(bench: Bench) -> str:
    """The rest of the same self-test."""
    if not bench.report.passed:
        raise Failed("sandbox", bench.report.detail(), bench.report.text())
    return "%d checks" % len(bench.report.checks)


def _gpu(bench: Bench) -> str:
    problem = sandbox.gpu_test(bench.own, _folder(bench, "gpu"), make=bench.make)
    if problem:
        raise Failed("test", problem)
    return ""


def _folder(bench: Bench, name: str) -> Path:
    folder = bench.folder / name
    folder.mkdir(mode=0o700)
    return folder


def _guard(bench: Bench, kind: str, memory_gb: float, seconds: float, expected: str) -> str:
    part = runner.Part(bench.own, _folder(bench, kind), runner.describe(kind, {}, memory_gb=memory_gb),
                       seconds=seconds, every=0.5, make=bench.make)
    began = time.monotonic()
    worked, reason, _ = part.run()
    detail = "%.1f seconds, %.2f GB; %s\n%s" % (time.monotonic() - began, part.peak_gb, reason or "no reason", part.log)
    if worked or reason != expected:
        raise Failed("test", detail)
    return detail.splitlines()[0]


def _memory(bench: Bench) -> str:
    return _guard(bench, "practice-memory", MEMORY_GB, 50, watchdog.MEMORY % MEMORY_GB)


def _time(bench: Bench) -> str:
    return _guard(bench, "practice-time", 4, SECONDS, watchdog.TIME)


def _practice(bench: Bench, name: str, base: int = 0, hold: int = 0) -> runner.Part:
    """One part of the practice run. ``base``: go on from the save of this step in the folder of that name."""
    model, folder = bench.folder / "model", bench.folder / name
    if not model.exists():
        models.make_tiny_model(model)
        models.inspect(model)           # our own made-up model passes our own rules
    if base:
        runner.clear(folder, keep_saves=True)
    else:
        folder.mkdir(mode=0o700)
    data = folder / "data"
    data.mkdir(mode=0o700)
    for part in ("train.jsonl", "valid.jsonl"):
        (data / part).write_text("".join('{"text": "practice line %d of the test"}\n' % n for n in range(8)))
    arguments = {"model": "practice", "dataset": "practice", "name": "practice", "iters": STEPS, "batch_size": 1,
                 "num_layers": 2, "rank": 4, "learning_rate": 1e-4, "max_seq_length": 128}
    about = runner.describe("gpu_lora_train", arguments, model=str(model), base=base, save_every=1, report_every=1,
                            resume="saves/0/%07d_adapters.safetensors" % base if base else "",
                            memory_gb=PRACTICE_MEMORY_GB, hold=hold)
    return runner.Part(bench.own, folder, about, seconds=PRACTICE_SECONDS, reads=(model,), every=0.2, make=bench.make)


def _finished(part: runner.Part, folder: Path) -> None:
    worked, reason, _ = part.run()
    if not worked:
        raise Failed("memory" if reason.startswith(watchdog.MEMORY[:30]) else "test", "%s\n%s" % (reason, part.log))
    newest = runner.saves(folder)
    if not newest or newest[0][0] != STEPS:
        raise Failed("test", "the last save is of step %s" % (newest[0][0] if newest else "none"))
    found = models.inspect(folder / "out", "adapter")["files"]
    if not all(path.suffix in ALLOWED for path in found):
        raise Failed("test", "the output has files that are not allowed")


def _training(bench: Bench) -> str:
    _finished(_practice(bench, "once"), bench.folder / "once")
    return "%d steps" % STEPS


def _pause(bench: Bench) -> str:
    """The same run again, paused after its fourth step: it goes on from there and ends with ten."""
    folder = bench.folder / "twice"
    part = _practice(bench, "twice", hold=HOLD)

    def pause(report: dict) -> None:
        if report.get("step", 0) > HOLD:
            part.end()

    part._on_progress = pause
    worked, reason, _ = part.run()
    newest = runner.saves(folder)
    if worked or reason or not newest or newest[0][0] != HOLD:
        raise Failed("test", "paused: %s, newest save %s\n%s" % (
            reason or worked, newest[0][0] if newest else "none", part.log))
    _finished(_practice(bench, "twice", base=HOLD), folder)
    return "paused after step %d, ended with step %d" % (HOLD, STEPS)


_OFF = " Use GPU stays off. Run the test again. If it fails again, the details say what to report."
# (name, what the page says while it runs, the sentence when it passed, the one when it did not, does it use the GPU,
# the check)
CHECKS = (
    ("mac", "Looking at this Mac", "This Mac can train models.",
     "Training needs a Mac with an Apple chip (M1 or newer).", False, _mac),
    ("files", "Checking the installed files", "The installed files are the right ones.",
     "Something in the installed files is missing or changed. Turn Use GPU on again to install them again.", False,
     _files),
    ("network", "Checking that a job cannot use the internet", "A training job cannot use the internet.",
     "This version of macOS can no longer keep training jobs off the internet, so Use GPU stays off. Nothing on this "
     "Mac was changed.", False, _network),
    ("sandbox", "Checking that a job stays in its own folder",
     "A training job cannot read your files or control other apps.",
     "This version of macOS can no longer keep a training job inside its own folder, so Use GPU stays off.", False,
     _sandbox),
    ("gpu", "Trying the GPU", "The GPU works.",
     "The training tools could not use this Mac's GPU in the protected space jobs run in. Restart the Mac and run the "
     "test again.", True, _gpu),
    ("memory guard", "Checking that a job that needs too much memory is stopped",
     "A job that needs too much memory is stopped.", "The memory guard did not stop a test job." + _OFF, True, _memory),
    ("time guard", "Checking that a job that runs too long is stopped", "A job that runs too long is stopped.",
     "The time guard did not stop a test job." + _OFF, True, _time),
    ("training", "Training for practice", "A short practice run of training worked.",
     "A short practice run of training did not finish." + _OFF, True, _training),
    ("pause", "Checking pause and resume", "A paused job goes on where it was saved.",
     "A test job did not go on correctly after a pause." + _OFF, True, _pause),
)
