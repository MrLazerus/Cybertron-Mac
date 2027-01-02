"""The backend of a computer that cannot train: it says so, and does nothing."""
from __future__ import annotations

from pathlib import Path

from cybertron_common.hostgpu import CAPABILITIES, HostGpuError

from .base import Backend, Handle, JobProgress, Progress

REASON = "Not available on this device."


class NoBackend(Backend):
    name = "none"

    def detect(self) -> dict:
        return {"name": "", "memory_gb": 0, "gpu_cores": 0, "usable": False, "reason": REASON}

    def capabilities(self) -> dict:
        return dict.fromkeys(CAPABILITIES, False)

    def tools(self) -> list:
        return []

    def preflight(self, progress: Progress) -> dict:
        return {"passed": False, "failure": "other", "gpu_seconds": 0,
                "steps": [{"name": "device", "ok": False, "text": REASON, "detail": ""}]}

    def import_dataset(self, path: Path, name: str, owner: str = "") -> dict:
        raise HostGpuError(REASON)

    def models(self, owner: str = "") -> list:
        return []

    def datasets(self, owner: str) -> list:
        return []

    def results(self, owner: str) -> list:
        return []

    def artifact(self, owner: str, result: str, file: str) -> Path:
        raise HostGpuError(REASON)

    def start(self, job: dict, folder: Path, on_progress: JobProgress) -> Handle:
        raise HostGpuError(REASON)
