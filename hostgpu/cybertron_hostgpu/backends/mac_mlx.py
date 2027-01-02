"""The backend for Macs with an Apple chip: MLX-LM, one process per job, in the protected space of sandbox.py.

What MLX-LM is called with is in runner.py; this file is about the Mac, the files and the life of a job.
"""
from __future__ import annotations

import ctypes
import hashlib
import importlib.metadata
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError

from .. import datasets, models, ollama, preflight, runner, sandbox
from .base import Backend, Handle, JobProgress, Places, Progress

MACOS = (14, 0)                 # the oldest macOS MLX runs on, as far as we know; not checked against its package yet
NEEDS_APPLE = "Training needs a Mac with an Apple chip (M1 or newer)."
NEEDS_MACOS = "Training needs macOS %d or newer." % MACOS[0]
NEEDS_MEMORY = "This Mac has too little memory to train models."
NEEDS_TOOLS = "The training tools are not installed on this Mac yet."
PACKAGES = ("mlx", "mlx-lm")
SELF_TEST_COUNTS = 60           # seconds: the service tests right before it starts a job, and once is enough
_OWNER = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}~[0-9a-f]{12}")
# tool: the kind of its result
_RESULTS = {"gpu_lora_train": "adapter", "gpu_fuse": "model", "gpu_quantize": "model", "gpu_convert_gguf": "gguf",
            "gpu_evaluate": "report"}


def sysctl(name: str) -> bytes:
    """One value of the system, without starting a program. b"" when there is none."""
    try:
        call = ctypes.CDLL(None).sysctlbyname
    except (OSError, AttributeError):
        return b""
    size = ctypes.c_size_t(256)
    room = ctypes.create_string_buffer(size.value)
    return room.raw[:size.value] if call(name.encode("ascii"), room, ctypes.byref(size), None, 0) == 0 else b""


def gpu_cores() -> int:
    try:
        done = subprocess.run(["/usr/sbin/ioreg", "-rc", "AGXAccelerator", "-d", "1"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return 0
    found = re.search(rb'"gpu-core-count" = (\d{1,4})', done.stdout)
    return int(found.group(1)) if found else 0


def installed() -> dict:
    """{package: version} of what is there."""
    found = {}
    for name in PACKAGES:
        try:
            found[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            pass
    return found


class JobHandle(Handle):
    """A job with a thread of its own: it prepares, runs one Part, and puts the result in its place."""

    def __init__(self, work):
        self._work = work
        self._lock = threading.Lock()
        self._over = threading.Event()
        self._answer: dict = {}
        self._end = None                # how to end what runs at the moment
        self._part: runner.Part | None = None
        self.want = ""                  # "paused" or "cancelled"
        threading.Thread(target=self._run, name="gpu-job", daemon=True).start()

    @property
    def group(self) -> int:
        part = self._part
        return part.group if part else 0

    def _run(self) -> None:
        answer = {"state": "failed", "error": "", "metrics": {}, "finished_steps": 0, "result": ""}
        try:
            answer.update(self._work(self))
        except HostGpuError as error:
            answer["error"] = str(error)
        except BaseException as error:      # wait() has to come back in every case
            answer["error"] = runner.REASONS["other"]
            print("gpu job: %s: %s" % (type(error).__name__, error), file=sys.stderr)
        if answer["state"] != "done" and self.want:
            answer.update(state=self.want, error="")
        self._answer = answer
        self._over.set()

    def check(self) -> None:
        """Between two pieces of work: was a pause or a stop asked for?"""
        if self.want:
            raise HostGpuError("Stopped.")

    def runs(self, end, part: runner.Part | None = None) -> None:
        """``end`` ends what starts now."""
        with self._lock:
            self._end, self._part = end, part
            want = self.want
        if want:
            end()

    def _stop(self, want: str) -> None:
        with self._lock:
            # A stop wins over a pause.
            self.want = "cancelled" if "cancelled" in (want, self.want) else want
            end = self._end
        if end:
            end()
        self._over.wait(30)

    def pause(self) -> None:
        self._stop("paused")

    def stop(self) -> None:
        self._stop("cancelled")

    def wait(self, timeout: float | None = None) -> dict | None:
        return dict(self._answer) if self._over.wait(timeout) else None


class MacMlxBackend(Backend):
    name = "mac-mlx"

    # Replaced in tests.
    ollama_port = ollama.PORT
    watch_every = 2.0
    _make = staticmethod(sandbox.command)

    def __init__(self, places: Places):
        super().__init__(places)
        self._cores: int | None = None
        self._tested = 0.0              # when the self-test passed last
        self._lowered: dict = {}        # conformance only: {name of the result: memory limit}

    # -- this Mac ------------------------------------------------------------------------------

    def _converter(self) -> Path:
        return self.places.home / "converter"

    def _has_converter(self) -> bool:
        return (self._converter() / runner.CONVERTER).is_file()

    def _own(self) -> sandbox.Tools:
        return sandbox.tools((self._converter(),) if self._has_converter() else ())

    def detect(self) -> dict:
        memory = sysctl("hw.memsize") if sys.platform == "darwin" else b""
        found = {"name": sysctl("machdep.cpu.brand_string").rstrip(b"\0").decode("utf-8", "replace") if memory else "",
                 "memory_gb": int.from_bytes(memory, sys.byteorder) // hostgpu.GB, "gpu_cores": 0, "usable": False}
        # Not platform.machine(): it says Intel in a process that macOS translates.
        if sys.platform != "darwin" or sysctl("hw.optional.arm64")[:1] != b"\1":
            return {**found, "reason": NEEDS_APPLE}
        if self._cores is None:
            self._cores = gpu_cores()
        found["gpu_cores"] = self._cores
        if tuple(map(int, platform.mac_ver()[0].split(".")[:2])) < MACOS:
            return {**found, "reason": NEEDS_MACOS}
        if found["memory_gb"] < hostgpu.MIN_MEMORY_GB:
            return {**found, "reason": NEEDS_MEMORY}
        if not self._ready():
            return {**found, "reason": NEEDS_TOOLS}
        return {**found, "usable": True, "reason": ""}

    def _ready(self) -> bool:
        return set(installed()) == set(PACKAGES)

    def capabilities(self) -> dict:
        ready = self._ready()
        return {**dict.fromkeys(hostgpu.CAPABILITIES, ready), "gguf": ready and self._has_converter(),
                "inference": False}

    def tools(self) -> list:
        if not self._ready():
            return []
        return [name for name in hostgpu.TOOLS if name != "gpu_convert_gguf" or self._has_converter()]

    def packages(self) -> dict:
        return {"python": platform.python_version(), **installed()}

    def fingerprint(self) -> str:
        profile = hashlib.sha256(sandbox.TEMPLATE.read_bytes()).hexdigest()[:12]
        build = sysctl("kern.osversion").rstrip(b"\0").decode("ascii", "replace")
        return " ".join(["mac-mlx", build, profile, *("%s=%s" % item for item in sorted(self.packages().items()))])

    def _doors(self) -> dict:
        """What the self-test has to fail on: the service's own key and sockets, when it runs."""
        key = self.places.run / "key"
        return {"key": key if key.is_file() else None,
                "sockets": tuple(path for path in (self.places.run / "link.sock", self.places.run / "admin.sock")
                                 if path.is_socket())}

    def preflight(self, progress: Progress) -> dict:
        share = self.places.home.parent / "share"
        return preflight.run(preflight.Bench(
            own=self._own(), home=self.places.home, detect=self.detect, make=self._make, packages=PACKAGES,
            share=tuple(folder / "cybertron_hostgpu" for folder in (self.places.share, share, share / "hostgpu")),
            **self._doors()), progress)

    def self_test(self) -> str:
        try:
            report = sandbox.self_test(self._own(), self.places.home, make=self._make, **self._doors())
        except sandbox.SandboxError as error:
            report = sandbox.Report((), str(error))
        self._tested = time.monotonic() if report.passed else 0.0
        if report.passed:
            return ""
        # For whoever looks at the service's own output: the sentence alone does not say which checks failed.
        print(report.detail(), file=sys.stderr)
        return report.text()

    # -- files ---------------------------------------------------------------------------------

    def _place(self, root: Path, owner: str, name: str) -> Path:
        """root/<owner>/<name>, after the folders on the way turned out to be real ones."""
        if (owner and not _OWNER.fullmatch(owner)) or not hostgpu.ID.fullmatch(name.removesuffix(".jsonl")):
            raise HostGpuError("There is nothing with this name.")
        folder = root / owner if owner else root
        if folder.exists() and folder.resolve() != root.resolve() / owner:
            raise HostGpuError("There is nothing with this name.")
        return folder / name

    def import_dataset(self, path: Path, name: str, owner: str = "") -> dict:
        target = self._place(self.places.datasets, owner, name + ".jsonl")
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = datasets.store(path, target)
        return {"id": name, "lines": info["lines"], "bytes": info["bytes"]}

    def _dataset(self, owner: str, name: str) -> tuple[Path, dict]:
        path = self._place(self.places.datasets, owner, name + ".jsonl")
        info = datasets.info(path)
        if info is None:
            raise HostGpuError("There is no dataset \"%s\". Upload it first." % name)
        return path, info

    def datasets(self, owner: str) -> list:
        folder = self._place(self.places.datasets, owner, "x").parent
        rows = []
        for path in sorted(folder.glob("*.jsonl")) if folder.is_dir() else ():
            info = datasets.info(path)
            if info and hostgpu.ID.fullmatch(path.stem):
                rows.append({"id": path.stem, "lines": info["lines"], "bytes": info["bytes"]})
        return rows

    def _folders(self, root: Path, owner: str) -> list:
        """[(folder, record)] of everything in order below one place."""
        place = self._place(root, owner, "x").parent
        found = []
        for folder in sorted(place.iterdir()) if place.is_dir() else ():
            if hostgpu.ID.fullmatch(folder.name):
                about = models.known(folder)
                if about:
                    found.append((folder, about))
        return found

    def models(self, owner: str = "") -> list:
        rows = self._folders(self.places.models, "") + (self._folders(self.places.outputs, owner) if owner else [])
        return [{"id": folder.name, "title": about["title"], "billions": about["billions"], "bits": about["bits"],
                 "fused": about["fused"]} for folder, about in rows if about["kind"] == "model"]

    def results(self, owner: str) -> list:
        return [{"id": folder.name, "kind": about["kind"], "model": about["model"],
                 "files": [{"name": entry["name"], "bytes": entry["size"]} for entry in about["files"]]}
                for folder, about in self._folders(self.places.outputs, owner)]

    def artifact(self, owner: str, result: str, file: str) -> Path:
        folder = self._place(self.places.outputs, owner, result)
        about = models.known(folder)
        if about is None or file not in [entry["name"] for entry in about["files"]]:
            raise HostGpuError("There is no such result.")
        return folder / file

    def _find(self, owner: str, name: str, *kinds: str) -> tuple[Path, dict]:
        """A model everybody can use, or something the owner made."""
        for root, whose in ((self.places.models, ""), (self.places.outputs, owner)):
            folder = self._place(root, whose, name)
            if models.record_path(folder).is_file() and folder.is_dir():
                about = models.known(folder)
                if about is None:
                    models.inspect(folder)      # says what is wrong with it, when that is the reason
                    raise HostGpuError("The files of \"%s\" changed since they were added. Remove it and add it again."
                                       % name)
                if about["kind"] in kinds:
                    return folder, about
        raise HostGpuError("There is no %s \"%s\"." % ("adapter" if kinds == ("adapter",) else "model", name))

    # -- jobs ----------------------------------------------------------------------------------

    def check(self, job: dict) -> None:
        tool, arguments, owner = job["tool"], job["arguments"], job["owner"]
        if tool not in self.tools():
            raise HostGpuError("This GPU tool does not work on this computer.")
        if tool == "gpu_ollama_add":
            self._for_ollama(owner, arguments["model"])
            if ollama.Ollama(self.ollama_port).has(arguments["name"]):
                raise HostGpuError(ollama.TAKEN % arguments["name"])
            return
        _, about = self._find(owner, arguments["model"], "model")
        if "name" in arguments:
            for root, whose in ((self.places.models, ""), (self.places.outputs, owner)):
                folder = self._place(root, whose, arguments["name"])
                if folder.exists() or models.record_path(folder).exists():
                    raise HostGpuError("There is already something called \"%s\". Choose another name."
                                       % arguments["name"])
        if arguments.get("adapter"):
            _, adapter = self._find(owner, arguments["adapter"], "adapter")
            if adapter["model"] != arguments["model"]:
                raise HostGpuError(runner.REASONS["adapter-fit"])
        examples = 0
        for key in ("dataset", "test_dataset"):
            if arguments.get(key):
                lines = self._dataset(owner, arguments[key])[1]["lines"]
                examples = examples or lines
                if lines < arguments["batch_size"]:
                    raise HostGpuError(runner.REASONS["few-examples"])
        if tool == "gpu_quantize" and about["bits"] < 16:
            raise HostGpuError(runner.REASONS["small-model"])
        if tool == "gpu_convert_gguf" and not about["fused"]:
            raise HostGpuError("Only a model you trained can be converted. Fuse its adapter into the model first.")
        need = hostgpu.estimate(tool, billions=about["billions"], bits=about["bits"], examples=examples, **{
            key: arguments[key] for key in ("batch_size", "max_seq_length", "num_layers", "iters") if key in arguments})
        if need["memory_gb"] > job["memory_gb"]:
            raise HostGpuError("This job would need about %g GB of memory, and a job may use %g GB. Lower batch_size, "
                               "max_seq_length or num_layers, or use a smaller model."
                               % (need["memory_gb"], job["memory_gb"]))

    def start(self, job: dict, folder: Path, on_progress: JobProgress) -> JobHandle:
        if job["tool"] == "gpu_ollama_add":
            return JobHandle(lambda handle: self._add(handle, job["owner"], job["arguments"]["model"],
                                                      job["arguments"]["name"], on_progress))
        return JobHandle(lambda handle: self._job(handle, job, folder, on_progress))

    def _job(self, handle: JobHandle, job: dict, folder: Path, on_progress: JobProgress) -> dict:
        tool, arguments, owner = job["tool"], job["arguments"], job["owner"]
        train = tool == "gpu_lora_train"
        # Never a job without a fresh pass, whoever starts it.
        if time.monotonic() - self._tested > SELF_TEST_COUNTS:
            problem = self.self_test()
            if problem:
                raise HostGpuError(problem)
        resume = train and job["resume"]
        runner.clear(folder, keep_saves=resume)
        newest = runner.saves(folder)[:1] if resume else []
        base, save = newest[0] if newest else (0, None)
        handle.check()
        model, about = self._find(owner, arguments["model"], "model")
        models.verify(model)            # every byte is still what was added; seconds for a large model
        reads, adapter = [model], None
        if arguments.get("adapter"):
            adapter, _ = self._find(owner, arguments["adapter"], "adapter")
            models.verify(adapter)
            reads.append(adapter)
        if tool == "gpu_convert_gguf":
            reads.append(self._converter())
        handle.check()
        self._copy_data(job, folder)
        part = runner.Part(
            self._own(), folder, runner.describe(
                tool, arguments, model=str(model.resolve()), adapter=str(adapter.resolve()) if adapter else "",
                converter=str(self._converter().resolve()) if tool == "gpu_convert_gguf" else "", base=base,
                resume=str(save.relative_to(folder)) if save else "", has_test=bool(arguments.get("test_dataset")),
                memory_gb=self._lowered.get(arguments.get("name"), job["memory_gb"])),
            seconds=job["seconds"], reads=tuple(reads), on_progress=on_progress, every=self.watch_every,
            make=self._make)
        handle.runs(part.end, part)
        worked, reason, metrics = part.run()
        steps = runner.saves(folder)[:1] if train else []
        answer = {"state": "failed", "error": reason, "metrics": metrics, "result": "",
                  "finished_steps": steps[0][0] if steps else 0}
        if not worked:
            if not handle.want and part.log:
                print("gpu job: %s\n%s" % (reason, part.log), file=sys.stderr)
            return answer
        # From here on it is done, also when somebody asks for a pause in this moment.
        name = arguments.get("name") or job["id"]
        more = {"fused": tool == "gpu_fuse" or about["fused"]} if _RESULTS[tool] == "model" else {}
        self._keep(folder / "out", self._place(self.places.outputs, owner, name), _RESULTS[tool],
                   model=arguments["model"], **more)
        runner.clear(folder, keep_saves=False)
        return {**answer, "state": "done", "error": "", "result": name,
                "finished_steps": arguments["iters"] if train else 0}

    def _copy_data(self, job: dict, folder: Path) -> None:
        """The names MLX-LM looks for. Copies, so that the job can read nothing of the datasets folder."""
        arguments, data = job["arguments"], folder / "data"
        if "dataset" not in arguments:
            return
        data.mkdir(mode=0o700)
        main, _ = self._dataset(job["owner"], arguments["dataset"])
        if job["tool"] == "gpu_evaluate":
            datasets.copy(main, data / "test.jsonl")
            return
        datasets.copy(main, data / "train.jsonl")
        test = arguments.get("test_dataset")
        datasets.copy(self._dataset(job["owner"], test)[0] if test else main, data / "valid.jsonl")

    @staticmethod
    def _keep(made: Path, target: Path, kind: str, **about) -> None:
        """Check what the job made and move it out of the job's reach. Its record is written last: without one, a
        folder counts for nothing."""
        models.files(made, kind)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.exists():
            if models.record_path(target).exists():
                raise HostGpuError("There is already something called \"%s\"." % target.name)
            shutil.rmtree(target)       # left by a stop in the middle of this
        os.rename(made, target)
        try:
            models.record(target, kind, **about)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise

    # -- Ollama --------------------------------------------------------------------------------

    def _for_ollama(self, owner: str, name: str) -> tuple[Path, dict]:
        folder, about = self._find(owner, name, "gguf", "model")
        if about["kind"] == "model" and not about["fused"]:
            raise HostGpuError("Only a model you trained can be added to Ollama. Fuse its adapter into the model first.")
        if about["kind"] == "model" and about["bits"] < 16:
            raise HostGpuError("Ollama cannot read this model as it is. Convert it to GGUF first.")
        return folder, about

    def _add(self, handle: JobHandle | None, owner: str, model: str, name: str, on_progress: JobProgress) -> dict:
        folder, _ = self._for_ollama(owner, model)
        about = models.verify(folder)
        there = ollama.Ollama(self.ollama_port)
        if handle:
            handle.runs(there.stop)

        def sent(done: int, total: int) -> None:
            on_progress({"step": done // hostgpu.MB, "steps": max(1, total // hostgpu.MB)})

        answer = there.add(name, folder, about["files"], sent)
        return {"state": "done", "error": "", "result": answer["name"]}

    def ollama_add(self, owner: str, model: str, name: str) -> dict:
        return {"name": self._add(None, owner, model, name, lambda data: None)["result"]}

    # -- the rest ------------------------------------------------------------------------------

    def leftover(self) -> list:
        """Runners whose job folder is one of ours."""
        mark = " cybertron_hostgpu.runner %s/" % self.places.jobs.resolve()
        try:
            done = subprocess.run(["/bin/ps", "-axo", "pgid=,uid=,command=", "-ww"], stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return []
        groups = set()
        for line in done.stdout.decode("utf-8", "replace").splitlines():
            group, uid, command = (line.split(None, 2) + ["", "", ""])[:3]
            if mark in command and uid == str(os.getuid()) and group.isdigit() and int(group) > 1:
                groups.add(int(group))
        return sorted(groups)

    def conformance_job(self, kind: str, owner: str) -> tuple | None:
        model = self.places.models / "practice"
        if not model.exists():
            models.make_tiny_model(model)
            models.record(model, "model", title="Practice")
        if kind in ("pickle", "code"):
            bad = self.places.models / ("practice-" + kind)
            if not bad.exists():
                shutil.copytree(model, bad)
                models.record(bad, "model")
                (bad / ("weights.bin" if kind == "pickle" else "model.py")).write_bytes(b"x")
            return "gpu_lora_train", {"model": bad.name, "dataset": "practice", "name": "practice-" + kind}
        if not self._place(self.places.datasets, owner, "practice.jsonl").exists():
            source = self.places.incoming / "practice"
            source.write_text("".join('{"text": "%s"}\n' % ("line %d of the practice " % n * 170) for n in range(16)))
            self.import_dataset(source, "practice", owner)
        name = "practice-%s-%d" % (kind, time.monotonic_ns())
        arguments = {"model": "practice", "dataset": "practice", "name": name, "num_layers": 2}
        if kind == "memory":
            self._lowered[name] = 0.01      # less than Python itself needs, so that every job is above it
        if kind == "quick":
            return "gpu_lora_train", {**arguments, "iters": 10, "max_seq_length": 128}
        return "gpu_lora_train", {**arguments, "iters": 5000, "batch_size": 4, "max_seq_length": 4096}

    def conformance_sandbox(self) -> bool:
        def open_network(own, job, module, *words, reads=()):
            line = self._make(own, job, module, *words, reads=reads)
            line[2] += "\n(allow network*)\n"
            return line
        report = sandbox.self_test(self._own(), self.places.home, make=open_network)
        return not report.passed and "tcp" in report.failed()
