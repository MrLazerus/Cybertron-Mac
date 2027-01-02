"""The 13 points a backend has to pass before it may be called conformant.

``make test`` runs them with a fake backend: that proves the cases and the shared core. A developer runs them with the
real one: ``cybertron gpu test --conformance``. Only that result says something about a backend. A point the backend
offers no job for is "not checked", which is not a pass.

Point 10, the sudo rule, is kept by the launcher and the programs' machine; what the service has to do with it is that
an "off" kills the key, so that half is checked here.
"""
from __future__ import annotations

import argparse
import secrets
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from cybertron_common import hostgpu

from .backends import load
from .backends.base import Backend, Places, owner_key
from .link import Wire
from .service import Service

PROGRAM, CREATED = "conformance", "2027-01-01T00:00:00Z"
RESULT_KINDS = (".safetensors", ".gguf", ".json")


class LinkClient:
    """The control server's half of the link, as small as it can be."""

    def __init__(self, path: Path, key: bytes, seconds: float = 30):
        self.conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.conn.settimeout(seconds)
        self.conn.connect(str(path))
        self._seconds, self.wire = seconds, Wire(self.conn)
        import json
        hello = json.loads(self.wire.line(1024, seconds))
        own = secrets.token_hex(hostgpu.NONCE_BYTES)
        self.wire.send(hostgpu.canonical({"nonce": own, "mac": hostgpu.hello_mac(key, "server", hello["nonce"], own)})
                       + b"\n")
        answer = json.loads(self.wire.line(1024, seconds))
        if not hostgpu.same(answer.get("mac"), hostgpu.hello_mac(key, "host", hello["nonce"], own)):
            raise hostgpu.HostGpuError("The other side does not have the key.")
        self.seal = hostgpu.Seal(key, "server", hello["nonce"], own)

    def ask(self, verb: str, body: bytes = b"", **fields) -> dict:
        return self.ask_raw({"verb": verb, **fields}, body)[0]

    def ask_raw(self, content: dict, body: bytes = b"") -> tuple[dict, bytes]:
        self.wire.send(self.seal.seal(content, body))
        head = hostgpu.parse_head(self.wire.line(hostgpu.HEAD_BYTES + 1, self._seconds))
        out = self.wire.body(head["size"], self._seconds) if head["size"] else b""
        return self.seal.open(head, out), out

    def close(self) -> None:
        self.conn.close()


def approved(service: Service, tool: str, arguments: dict, approval: str = "", program: str = PROGRAM,
             created: str = CREATED) -> dict:
    """The fields of a message after the owner said yes to exactly these arguments."""
    return {"program": program, "created": created, "approval": approval or "ap-" + secrets.token_hex(6),
            "digest": hostgpu.params_digest(tool, arguments, program, created, service.backend.name, service.device)}


class Suite:
    def __init__(self, service: Service, seconds: float = 120):
        self.service, self.seconds = service, seconds
        self.key = service.accept("terminal", 60)
        self.client = LinkClient(service.link.path, self.key)
        self.owner = owner_key(PROGRAM, CREATED)

    def run(self) -> list[dict]:
        out = []
        for number, (name, case) in enumerate(CASES, 1):
            try:
                found = case(self)
                result = "not checked" if found is None else "ok" if found else "FAILED"
                detail = ""
            except Exception as error:      # a case that breaks has not passed
                result, detail = "FAILED", "%s: %s" % (type(error).__name__, error)
            out.append({"point": number, "name": name, "result": result, "detail": detail})
        return out

    # -- help ------------------------------------------------------------------------------------

    def submit(self, kind: str, **more) -> dict | None:
        found = self.service.backend.conformance_job(kind, self.owner)
        if found is None:
            return None
        tool, arguments = found
        arguments = hostgpu.check_arguments(tool, arguments)
        return self.client.ask("submit", tool=tool, arguments=arguments,
                               **{**approved(self.service, tool, arguments), **more})

    def until(self, job: str, *states: str, seconds: float = 0) -> dict:
        end = time.monotonic() + (seconds or self.seconds)
        while True:
            found = self.client.ask("job", program=PROGRAM, job=job)["job"]
            if found["state"] in states:
                return found
            if time.monotonic() > end:
                raise TimeoutError("the job is %s" % found["state"])
            time.sleep(0.05)

    def clear(self) -> None:
        self.client.ask("cancel_all", program="")
        end = time.monotonic() + self.seconds
        while any(job["state"] not in hostgpu.JOB_ENDED for job in self.client.ask("jobs")["jobs"]):
            if time.monotonic() > end:
                raise TimeoutError("the jobs do not end")
            time.sleep(0.05)

    # -- the points ------------------------------------------------------------------------------

    def handshake(self) -> bool:
        shake = hostgpu.check_handshake(self.client.ask("state")["handshake"])
        return shake["state"] == "on" and all(shake["capabilities"][name] is False or name in hostgpu.CAPABILITIES
                                              and shake["capabilities"][name] is True for name in hostgpu.CAPABILITIES)

    def strict(self) -> bool:
        ask = self.client.ask
        bad = [ask("explode"), ask("pause", job="x"), ask("job", program=PROGRAM), ask("job", program="../x", job="y")]
        fields = approved(self.service, "gpu_lora_train", {})
        bad.append(ask("submit", tool="gpu_shell", arguments={}, **fields))
        bad.append(ask("submit", tool="gpu_lora_train", arguments={"model": "m", "iters": "5"}, **fields))
        return not any(answer["ok"] for answer in bad)

    def no_network(self) -> bool | None:
        noticed = self.service.backend.conformance_sandbox()
        return None if noticed is None else noticed and self.service.backend.self_test() == ""

    def memory(self) -> bool | None:
        answer = self.submit("memory")
        if answer is None:
            return None
        return "memory" in self.until(answer["job"]["id"], *hostgpu.JOB_ENDED)["error"]

    def time_limit(self) -> bool | None:
        """The preflight has the real one: a job with a limit of seconds. It is a step of its own there."""
        steps = (self.service.checked() or {}).get("steps") or []
        found = [step for step in steps if "time" in step["name"]]
        return found[0]["ok"] if found else None

    def queue(self) -> bool | None:
        first = self.submit("long")
        if first is None:
            return None
        self.until(first["job"]["id"], "running")
        rest = [self.submit("long") for _ in range(hostgpu.LIMITS["jobs_queued"] + 1)]
        places = [answer["job"]["place"] for answer in rest[:-1]]
        running = [job for job in self.client.ask("jobs")["jobs"] if job["state"] == "running"]
        self.clear()
        return places == [1, 2, 3] and not rest[-1]["ok"] and rest[-1]["code"] == "full" and len(running) == 1

    def approval(self) -> bool | None:
        answer = self.submit("quick", digest="0" * 64)
        return None if answer is None else not answer["ok"] and answer["code"] == "digest"

    def pause(self) -> bool | None:
        answer = self.submit("long")
        if answer is None:
            return None
        job = answer["job"]["id"]
        self.until(job, "running")
        end = time.monotonic() + self.seconds
        while self.client.ask("job", program=PROGRAM, job=job)["job"]["step"] < 1 and time.monotonic() < end:
            time.sleep(0.05)
        forged = self.client.ask("resume", job=job)
        self.client.ask("pause")
        held = self.until(job, "paused")
        self.client.ask("resume")
        again = self.until(job, "running")
        self.clear()
        return not forged["ok"] and again["id"] == held["id"] and again["digest"] == held["digest"]

    def outputs(self) -> bool | None:
        answer = self.submit("quick")
        if answer is None:
            return None
        if self.until(answer["job"]["id"], *hostgpu.JOB_ENDED)["state"] != "done":
            return False
        files = [file["name"] for row in self.client.ask("workspace", program=PROGRAM, created=CREATED)["results"]
                 for file in row["files"]]
        return bool(files) and all(name.endswith(RESULT_KINDS) for name in files)

    def record(self) -> bool:
        return self.service.audit.verify()["ok"]

    def bad_models(self) -> bool | None:
        answers = [self.submit("pickle"), self.submit("code")]
        return None if None in answers else not any(answer["ok"] for answer in answers)

    def sudo(self) -> bool:
        """The last but one: nobody gets in with the key of before, once Use GPU is off."""
        self.service.off("sudo")
        try:
            LinkClient(self.service.link.path, self.key, 2)
        except (OSError, EOFError, ValueError, hostgpu.HostGpuError):
            return not (self.service.places.run / "key").exists()
        return False

    def off(self) -> bool | None:
        """With a job that runs, and within its time."""
        answer = self.submit("long")
        if answer is None:
            return None
        self.until(answer["job"]["id"], "running")
        began = time.monotonic()
        self.client.ask("off")
        ended = self.service.closed.wait(25)
        job = self.service.book.find(answer["job"]["id"])
        return ended and time.monotonic() - began < 20 and job["state"] == "cancelled"


CASES: tuple[tuple[str, Callable[[Suite], "bool | None"]], ...] = (
    ("The handshake is valid", Suite.handshake),
    ("Unknown tools, fields and types are refused", Suite.strict),
    ("No network, and the self-test notices an open profile", Suite.no_network),
    ("A job above the memory limit is stopped", Suite.memory),
    ("A job above the time limit is stopped", Suite.time_limit),
    ("One job runs, three wait, one more is refused", Suite.queue),
    ("No job without the approval of exactly this job", Suite.approval),
    ("Pause, and the same approved job goes on", Suite.pause),
    ("Outputs are safetensors, GGUF or JSON only", Suite.outputs),
    ("Model files with code in them are refused", Suite.bad_models),
    ("The record verifies", Suite.record),
    ("Off ends a running job in time", Suite.off),
    ("After off the key is dead", Suite.sudo),
)


def main() -> int:
    parser = argparse.ArgumentParser(prog="cybertron_hostgpu.conformance")
    parser.add_argument("--home", type=Path, required=True, help="the GPU folder whose packages and models are used")
    parser.add_argument("--backend", choices=hostgpu.BACKENDS, required=True)
    options = parser.parse_args()
    # Its jobs, its record and its sockets are its own; the folder in use is only looked at by the backend.
    with tempfile.TemporaryDirectory(prefix="ck-gpu-", dir="/tmp") as folder:
        places = Places(Path(folder).resolve() / "gpu")
        places.home.mkdir(mode=0o700)
        (places.home.parent / "share").symlink_to(options.home.parent / "share")
        places.venv.symlink_to(options.home / "venv")
        backend: Backend = load(options.backend, places)
        service = Service(places, backend, witness=lambda line: None, notifier=lambda key: True)
        try:
            if not service.test(lambda done, total, text: print("  %s" % text, flush=True))["passed"]:
                print("The preflight did not pass, so the points were not checked.")
                return 1
            rows = Suite(service).run()
        finally:
            service.off("test")
    for row in rows:
        print("%2d  %-11s %s%s" % (row["point"], row["result"], row["name"], "  (%s)" % row["detail"] if row["detail"] else ""))
    return 0 if all(row["result"] == "ok" for row in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
