"""The jobs the host knows, the order they run in, and the totals of a day. No threads here: the service has the lock.

Every job keeps its approval and the digest of what the owner approved, so that a job that goes on after a pause or an
upgrade can be compared with them again.
"""
from __future__ import annotations

import secrets
import time
from pathlib import Path

from cybertron_common.hostgpu import ID, JOB_ENDED, JOB_STATES, LIMITS

from .state import JOBS, read_json, stamp, write_json

DAY = 24 * 3600
KEEP = 200                      # jobs that ended; older ones are forgotten (the audit log still has them)
TIME_LIMIT = {"gpu_lora_train": LIMITS["train_hours"] * 3600}       # every other tool: other_hours

PUBLIC = ("id", "program", "tool", "state", "place", "step", "steps", "minutes_left", "created_at", "started_at",
          "finished_at", "model", "name", "unit", "approval", "digest", "metrics", "error", "paused_reason",
          "resumed_from")


def time_limit(tool: str) -> int:
    return TIME_LIMIT.get(tool, LIMITS["other_hours"] * 3600)


class JobBook:
    def __init__(self, home: Path):
        self._path = home / JOBS
        data = read_json(self._path, {})
        jobs = data.get("jobs")
        self.jobs: list[dict] = [job for job in jobs if self._readable(job)] if isinstance(jobs, list) else []
        self.ledger: list[dict] = [row for row in data.get("ledger") or [] if isinstance(row, dict)
                                   and isinstance(row.get("at"), (int, float)) and isinstance(row.get("seconds"), (int, float))]
        # Approvals of uploads that are complete: {approval: digest}. Those of jobs are in the jobs.
        used = data.get("used")
        self.used: dict[str, str] = used if isinstance(used, dict) else {}

    @staticmethod
    def _readable(job: object) -> bool:
        return (isinstance(job, dict) and ID.fullmatch(str(job.get("id"))) is not None and job.get("state") in JOB_STATES
                and isinstance(job.get("arguments"), dict) and set(PUBLIC) - {"place"} <= set(job)
                and {"owner", "created", "seconds", "finished_steps", "order", "accepted"} <= set(job))

    def save(self) -> None:
        ended = [job for job in self.jobs if job["state"] in JOB_ENDED]
        for job in ended[:-KEEP]:
            self.jobs.remove(job)
        for old in list(self.used)[:-500]:
            del self.used[old]
        write_json(self._path, {"jobs": self.jobs, "ledger": self.ledger, "used": self.used})

    def add(self, *, program: str, created: str, owner: str, tool: str, arguments: dict, approval: str, digest: str,
            now: float) -> dict:
        job = {
            "id": "job-%s-%s" % (time.strftime("%y%m%d", time.gmtime(now)), secrets.token_hex(4)),
            "program": program, "created": created, "owner": owner, "tool": tool, "arguments": arguments,
            "approval": approval, "digest": digest, "state": "queued", "step": 0, "steps": arguments.get("iters", 0),
            "minutes_left": None, "created_at": stamp(now), "started_at": "", "finished_at": "",
            "model": arguments.get("model", ""), "name": arguments.get("name", ""), "unit": arguments.get("unit", ""),
            "metrics": {}, "error": "", "paused_reason": "", "resumed_from": None,
            "seconds": 0, "finished_steps": 0, "order": now, "accepted": now}
        self.jobs.append(job)
        return job

    def find(self, job_id: str, program: str | None = None) -> dict | None:
        return next((job for job in self.jobs if job["id"] == job_id and program in (None, job["program"])), None)

    def by_approval(self, approval: str) -> dict | None:
        return next((job for job in self.jobs if job["approval"] == approval), None)

    def waiting(self) -> list[dict]:
        """Queued ones in the order they will run."""
        return sorted((job for job in self.jobs if job["state"] == "queued"), key=lambda job: job["order"])

    def public(self, job: dict) -> dict:
        out = {key: job.get(key) for key in PUBLIC}
        waiting = self.waiting()
        out["place"] = waiting.index(job) + 1 if job in waiting else 0
        return out

    # -- totals --------------------------------------------------------------------------------

    def spend(self, seconds: float, now: float) -> None:
        self.ledger = [row for row in self.ledger if row["at"] > now - DAY]
        if seconds > 0:
            self.ledger.append({"at": now, "seconds": round(seconds, 1)})

    def seconds_today(self, now: float) -> float:
        return sum(row["seconds"] for row in self.ledger if row["at"] > now - DAY)

    def jobs_today(self, now: float) -> int:
        return sum(1 for job in self.jobs if job["accepted"] > now - DAY)
