"""How the launcher, which is bash, talks to the service: ``python -I -m cybertron_hostgpu.ctl --home FOLDER WORD``.

The output is made for bash: fixed words, one per line, or KEY=value. Exit codes: 0 yes, 1 refused or failed (the
sentence is on standard error), 2 wrong use, 4 no service answers.

    status            STATE= REASON= CONNECTED= JOB= WAITING= PAUSED=
    ready | test      "progress <done> <total> <text>" lines, then "passed" or "failed <word> <text>"
    accept            the new key, 64 hex digits
    hello SECONDS     waits for the control server's signed hello
    pause resume off stop-all
    log [N]           the record, newest last        verify [--deep]   checks the chain (--deep: also the system log)
    add-model --name N --table FILE    looks at a downloaded model again and writes its record; no service is needed
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
from pathlib import Path

from cybertron_common.hostgpu import FAILURES, HostGpuError, clean_text

from .audit import AuditLog, system_log_lines
from .backends.base import Places

NO_SERVICE = 4


def ask(home: Path, question: str, patience: float, on_progress=None, **fields) -> dict | None:
    """The last line of the answer; None when nobody answers within ``patience`` seconds."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(min(patience, 5.0))
            conn.connect(str(home / "run" / "admin.sock"))
            conn.sendall(json.dumps({"ask": question, **fields}).encode() + b"\n")
            conn.settimeout(patience)
            with conn.makefile("rb") as file:
                for line in file:
                    data = json.loads(line)
                    if "progress" in data:
                        if on_progress:
                            on_progress(data["progress"])
                        continue
                    return data
    except (OSError, ValueError):
        pass
    return None


def one_line(text: object) -> str:
    return " ".join(str(text).split())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cybertron_hostgpu.ctl")
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--who", default="terminal")
    parser.add_argument("--timeout", type=float, default=0)
    parser.add_argument("--keep-jobs", action="store_true")
    parser.add_argument("--deep", action="store_true")
    parser.add_argument("word", choices=("status", "ready", "test", "accept", "hello", "pause", "resume", "off",
                                         "stop-all", "log", "verify", "add-model"))
    parser.add_argument("number", nargs="?", type=int, default=0)
    parser.add_argument("--name", default="")
    parser.add_argument("--table", type=Path)
    options = parser.parse_args(argv)
    word = options.word
    if word == "add-model":
        return add_model(options)
    if word in ("log", "verify"):
        return record(options)
    fields: dict = {"who": options.who}
    seconds = {"ready": 3600, "test": 3600, "off": 40, "stop-all": 15}.get(word, 20)
    if word == "hello":
        fields["seconds"] = options.number or 15
        seconds = fields["seconds"] + 5
    if word == "off" and options.keep_jobs:
        fields["keep_jobs"] = True

    def progress(data: dict) -> None:
        print("progress %d %d %s" % (data["done"], data["total"], one_line(data["text"])), flush=True)

    data = ask(options.home, word, options.timeout or seconds, progress, **fields)
    if data is None:
        print("The GPU part does not answer.", file=sys.stderr)
        return NO_SERVICE
    if not data.get("ok"):
        print(one_line(data.get("error") or FAILURES["other"]), file=sys.stderr)
        return 1
    if word == "status":
        for key in ("state", "reason", "connected", "job", "waiting", "paused"):
            print("%s=%s" % (key.upper(), one_line(data[key]).lower() if key == "connected" else one_line(data[key])))
    elif word == "accept":
        print(data["key"])
    elif word == "hello":
        return 0 if data["hello"] else 1
    elif word in ("ready", "test"):
        result = data["result"]
        if result["passed"]:
            print("passed")
            return 0
        bad = next((step for step in result.get("steps", ()) if not step["ok"]), {"text": "", "detail": ""})
        print("failed %s %s" % (result["failure"], one_line("%s %s" % (bad["text"], bad["detail"]))))
        return 1
    return 0


def add_model(options: argparse.Namespace) -> int:
    """The last look at a model of the shipped list: its files are the listed ones, and none of them is code."""
    from . import models
    try:
        entry = next(entry for entry in json.loads(options.table.read_bytes())["models"] if entry["name"] == options.name)
        models.record(Places(options.home).models / entry["name"], "model", title=entry["title"], listed=entry["files"])
    except (HostGpuError, OSError, StopIteration, ValueError, KeyError, TypeError) as error:
        print(one_line(error) or "The model is not on the list.", file=sys.stderr)
        return 1
    return 0


def record(options: argparse.Namespace) -> int:
    import getpass
    log = AuditLog(options.home, user=getpass.getuser())
    log.take_waiting()
    if options.word == "verify":
        found = log.verify(system_log_lines() if options.deep else None)
        print("%s (%d lines)" % (found["text"], found["entries"]))
        return 0 if found["ok"] else 1
    for entry in log.entries()[-(options.number or 50):]:
        data = entry.get("data") or {}
        more = " ".join("%s=%s" % (key, value) for key, value in data.items())
        print("%s  %-16s %s%s%s" % (entry.get("at", "?"), entry.get("event", "?"), clean_text(entry.get("text", "?")),
                                    " [%s]" % entry["who"] if entry.get("who") else "", "  " + more if more else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
