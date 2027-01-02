"""What the GPU service asks of a backend (Mac MLX, a CUDA one, the fake one of the tests).

The service owns: approvals, digests, the queue, the limits per day, pause, off, stop-all, the audit log and the link.
A backend owns: detection, the sandbox, model and dataset checks, running ONE job at a time, its memory and time
guard, and its files. Small questions settled here, so that both sides can be written at the same time:

owner       Files belong to a program, and a program that was deleted and made again is another one. So everything is
            kept per ``owner``: ``owner_key(program, created)``, a folder-safe text. Never build one in another way.
            ``owner`` "" means: shared, or every owner (each method says which).
ids         Everything that arrives was checked already: ids match hostgpu.ID, arguments come out of
            hostgpu.check_arguments. A backend still resolves real paths and refuses links, because ``..`` is not an
            id but a planted link could be one.
errors      Raise hostgpu.HostGpuError with one plain sentence. Any other exception is reported as "Something went
            wrong." and goes, cleaned, to the audit log.
texts       Everything given back may contain paths and raw trainer output: the service runs hostgpu.clean_text over it.
threads     Calls come from several threads. ``start`` returns at once; the job runs in processes of its own, in ONE
            process group per handle, so that the service can end it also when the backend hangs.
places      ``Places`` below. The service makes the folders (0700) before it calls a backend.
"""
from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

# progress(done, total, text): which step of a preflight or an import is running; text is plain words.
Progress = Callable[[int, int, str], None]
# on_progress({"step", "steps", "minutes_left", "metrics"}): any of these keys; called from a backend thread.
JobProgress = Callable[[dict], None]


def owner_key(program: str, created: str) -> str:
    return "%s~%s" % (program, hashlib.sha256(created.encode("utf-8")).hexdigest()[:12])


@dataclass(frozen=True)
class Places:
    """Every folder of the GPU part. ``home`` is $CYBERTRON_HOME/gpu."""
    home: Path

    run = property(lambda self: self.home / "run")                  # sockets, key, process ids; never for a job
    venv = property(lambda self: self.home / "venv")                # the private Python and its packages
    # The launcher's copy of our own files: cybertron_hostgpu/ and cybertron_common/, which the setup copies into the
    # packages of ``venv``. Next to it: gpu-install.json and gpu-models.json.
    share = property(lambda self: self.home.parent / "share" / "hostgpu")
    checked = property(lambda self: self.home / "checked.json")     # the last preflight; written by the service
    workspace = property(lambda self: self.home / "workspace")
    models = property(lambda self: self.workspace / "models")       # <model id>/, shared by all programs
    datasets = property(lambda self: self.workspace / "datasets")   # <owner>/<dataset id>.jsonl
    jobs = property(lambda self: self.workspace / "jobs")           # <owner>/<job id>/, the only place a job writes
    outputs = property(lambda self: self.workspace / "outputs")     # <owner>/<result id>/
    incoming = property(lambda self: self.workspace / "incoming")   # uploads that are not complete yet


class Handle(ABC):
    """One running job."""

    #: The process group of the job, or 0 when it has no process (any more). The service keeps it in run/ and ends the
    #: group with SIGKILL when stop() does not come back.
    group: int = 0

    @abstractmethod
    def pause(self) -> None:
        """End the processes after noting the newest save, so that the memory is free. wait() then says "paused"."""

    @abstractmethod
    def stop(self) -> None:
        """SIGTERM, then SIGKILL after 10 seconds. Comes back when the processes are gone. wait() says "cancelled"."""

    @abstractmethod
    def wait(self, timeout: float | None = None) -> dict | None:
        """None while it runs, else {"state", "error", "metrics", "finished_steps", "result"}:

        state           "done", "failed", "paused" or "cancelled"
        error           one plain sentence when failed ("Stopped: the job used more memory than it is allowed
                        (24 GB)."), else ""
        metrics         flat numbers and short texts, e.g. {"train_loss", "test_loss", "peak_memory_gb",
                        "seconds_per_1000_tokens"}
        finished_steps  the step of the newest complete save (0: nothing was saved)
        result          the id of the result in outputs/, or ""
        """


class Backend(ABC):
    """``name`` is one of hostgpu.BACKENDS."""

    name = "none"

    def __init__(self, places: Places):
        self.places = places

    @abstractmethod
    def detect(self) -> dict:
        """{"name", "memory_gb", "gpu_cores", "usable": bool, "reason": plain sentence when not usable}. Quick, and
        never starts a job."""

    @abstractmethod
    def capabilities(self) -> dict:
        """The names of hostgpu.CAPABILITIES, each True or False. "inference" is always False."""

    @abstractmethod
    def tools(self) -> list:
        """The names of hostgpu.TOOLS that work now (gpu_convert_gguf only with the converter installed)."""

    def packages(self) -> dict:
        """{package: version} for the handshake."""
        return {}

    def fingerprint(self) -> str:
        """Changes with the system and the package versions. A passed preflight counts only for the same one."""
        return self.name

    @abstractmethod
    def preflight(self, progress: Progress) -> dict:
        """{"passed": bool, "failure": one word of hostgpu.FAILURES or "", "gpu_seconds": number,
        "steps": [{"name", "ok", "text", "detail"}]}. Stops at the first step that fails. ``text``: the plain sentence
        people see. ``detail``: for the log. The service adds the audit-log step itself (step 10)."""

    def self_test(self) -> str:
        """The sandbox self-test alone, before every job and when Use GPU is turned on. "" or a plain sentence."""
        return ""

    # -- files ---------------------------------------------------------------------------------

    @abstractmethod
    def import_dataset(self, path: Path, name: str, owner: str = "") -> dict:
        """Check the complete upload at ``path`` (size and sha256 were compared already) line by line, move it to
        datasets/<owner>/<name>.jsonl (replacing an older one of that name) and return {"id", "lines", "bytes"}."""

    @abstractmethod
    def models(self, owner: str = "") -> list:
        """[{"id", "title", "billions", "bits", "fused"}]: the shared ones, and the owner's fused and smaller ones."""

    @abstractmethod
    def datasets(self, owner: str) -> list:
        """[{"id", "lines", "bytes"}]"""

    @abstractmethod
    def results(self, owner: str) -> list:
        """[{"id", "kind": "adapter|model|gguf|report", "model", "files": [{"name", "bytes"}]}], checked ones only."""

    @abstractmethod
    def artifact(self, owner: str, result: str, file: str) -> Path:
        """The real path of one file of results(), checked again (no link, allowed kind), else HostGpuError."""

    # -- jobs ----------------------------------------------------------------------------------

    def check(self, job: dict) -> None:
        """HostGpuError when the job cannot work: unknown model, dataset or adapter, name taken, estimate above the
        memory limit. Called when the job arrives, before it is queued. ``job`` as for start()."""

    @abstractmethod
    def start(self, job: dict, folder: Path, on_progress: JobProgress) -> Handle:
        """Start one job. ``folder`` is jobs/<owner>/<job id>, made by the service, and the same one after a pause.

        ``job``: {"id", "owner", "tool", "arguments" (checked, with defaults), "resume": bool, "finished_steps": int,
        "memory_gb": limit, "seconds": time that is left for it}. With ``resume`` the backend goes on from the newest
        complete save in ``folder``; without one it starts at step 0. Steps are counted over all parts of a job. The
        backend enforces ``memory_gb`` and ``seconds`` itself (watchdog.py); the service enforces the time again with
        a minute on top. gpu_ollama_add comes through here too; the backend calls its own ollama_add()."""

    def ollama_add(self, owner: str, model: str, name: str) -> dict:
        """Import a fused or GGUF model into the local Ollama. {"name": the name it has there}"""
        raise NotImplementedError

    def conformance_job(self, kind: str, owner: str) -> tuple | None:
        """For conformance.py only: (tool, arguments) of a small job of this kind for ``owner``, made ready to run.
        "quick" ends by itself within a minute, "long" runs for minutes and saves often, "memory" grows above its
        limit, "pickle" and "code" use a model folder with such a file. None: this backend has no such job."""
        return None

    def conformance_sandbox(self) -> bool | None:
        """For conformance.py only: True when the self-test notices a profile that leaves the network open."""
        return None

    def leftover(self) -> list:
        """Process groups of an earlier service that still run and are surely ours. The service ends them."""
        return []
