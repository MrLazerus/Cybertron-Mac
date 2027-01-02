#!/usr/bin/env python3
"""Does an older Cybertron still work with data that a newer one has written? (SPEC section 11)

    .venv/bin/python scripts/check_compat.py [--new REF] [--from X.Y.Z]

After an upgrade that fails, the old version is started again. Its database comes back from a snapshot, but
the brain files do not, and a snapshot can be unusable. So every release must leave data that the versions
it can be installed over still understand, or be marked as a manual one. make_release.py runs this check.

For each release tag in the history of REF (default: HEAD), from X.Y.Z (default: min_from in
docs/releases/limits.json) on, with both versions taken from git and run on this machine with a simulated grid
(CYBERTRON_FAKE=1) and a fake model:

  1. the old version creates programs, messages, brain files, routines and resources; a copy of the
     database is taken
  2. the new version opens the data, must show all of it, changes some, adds more and stops all programs
  3. the old version is started on that, must show all of it and still run an old and a new program. A version
     from before secrets were encrypted cannot read them, so there the API key is entered again first, as its
     user would have to. Nobody has to after a rollback: that is step 4
  4. the copy of the database is put back, and the old version must show its content and the brain files,
     and run a program
  5. the old version is started on a grid that the new version made from nothing

It covers the data made in ``create`` and ``change`` and compared in ``view`` below, and says nothing about
anything else. So a change that stores something new belongs in ``change``, which only the new version runs.
``create`` and ``view`` also run on the old one: add it there when every version from min_from on knows it.

This runs the code of every one of those tags as you. A tag outside the history of REF is never used: git
also fetches tags that somebody put on a branch nobody has looked at.
"""
from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterator

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "common"))

from cybertron_common import release  # noqa: E402

LIMITS_FILE = "docs/releases/limits.json"       # min_from, min_updater and launcher_min
START_SECONDS = 60
RUN_SECONDS = 90
MODEL_KEY = "not-a-real-key"        # the fake model refuses a request without it


class Failed(Exception):
    """The check did not pass, with the reason."""


class NotChecked(Failed):
    """An old version does not even work on its own data here, so nothing is known about the new one."""


# --- git --------------------------------------------------------------------------------------

def git(repo: Path, *arguments: str, out=subprocess.PIPE) -> bytes:
    """Output of a git command. Raises Failed with what git said. Settings, attributes and replaced objects
    that only this person has do not count: they could change what is in an archive."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1")
    settings = ("core.attributesFile=" + os.devnull, "core.autocrlf=false", "core.eol=lf", "tar.umask=0022")
    done = subprocess.run(["git", "-C", str(repo), *(word for setting in settings for word in ("-c", setting)), *arguments],
                          stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.PIPE, env=env)
    if done.returncode:
        raise Failed("git %s: %s" % (arguments[0], done.stderr.decode("utf-8", "replace").strip()))
    return done.stdout or b""


def commit_of(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", ref + "^{commit}").decode().strip()


def read_from(repo: Path, ref: str) -> Callable[[str], bytes]:
    """``read`` for release.describe_tree: a file as it is in the commit ``ref``."""
    return lambda name: git(repo, "cat-file", "blob", "%s:%s" % (ref, name))


def release_tags(repo: Path, history: str | None = None) -> list[str]:
    """The release tags of a repository, oldest version first. ``history``: only those this commit is built on."""
    found = []
    for tag in git(repo, "tag", "--list", "v*", *(["--merged", history] if history else [])).decode().split():
        with contextlib.suppress(release.ReleaseError):
            found.append((release.parse_version(release.parse_tag(tag)), tag))
    return [tag for _, tag in sorted(found)]


def earlier_tags(repo: Path, version: str, history: str | None, oldest: str = "0.0.0") -> list[str]:
    """The release tags from ``oldest`` up to, but not including, ``version``."""
    low, high = release.parse_version(oldest), release.parse_version(version)
    return [tag for tag in release_tags(repo, history) if low <= release.parse_version(tag[1:]) < high]


def same_layout(repo: Path, tags: list[str], layout: int, say: Callable[[str], None] = lambda text: None) -> list[str]:
    """Those of ``tags`` that can be upgraded from the web: an installation with another layout refuses it."""
    other = [tag for tag in tags if release.read_layout(read_from(repo, tag)) != layout]
    if other:
        say("Not checked, because their installations have another layout and cannot upgrade from the web: " + ", ".join(other))
    return [tag for tag in tags if tag not in other]


def read_limits(raw: bytes) -> dict:
    """The content of docs/releases/limits.json, kept from release to release."""
    try:
        data = json.loads(raw)
        limits = {"min_from": data["min_from"], "min_updater": data["min_updater"],
                  "launcher_min": {edition: data["launcher_min"][edition] for edition in release.EDITIONS}}
    except (ValueError, KeyError, TypeError) as exc:
        raise Failed("%s is not complete (%r)" % (LIMITS_FILE, exc)) from None
    for value in [limits["min_from"], limits["min_updater"], *limits["launcher_min"].values()]:
        release.parse_version(value)
    return limits


def unpack(repo: Path, ref: str, target: Path) -> Path:
    """The files of a commit, without touching the checkout."""
    with tempfile.TemporaryFile() as archive:
        git(repo, "archive", "--format=tar", ref, out=archive)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:") as files:
            files.extractall(target, filter="data")
    return target


# --- a running server -------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # 127.0.0.1, whatever the proxy settings


def call(port: int, method: str, path: str, body: object = None, seconds: float = 30) -> dict:
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method=method, headers={
        "X-Cybertron": "1", "Content-Type": "application/json"}, data=None if body is None else json.dumps(body).encode())
    try:
        with _opener.open(request, timeout=seconds) as answer:
            return json.loads(answer.read() or b"{}")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")[:300]
        raise Failed("%s %s answered %d: %s" % (method, path, exc.code, text)) from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise Failed("%s %s: %s" % (method, path, str(exc) or type(exc).__name__)) from None


@contextlib.contextmanager
def process(name: str, command: list[str], env: dict[str, str], folder: Path,
            ready: Callable[[], object]) -> Iterator[None]:
    """A server that runs until the block ends. What it writes goes to ``folder``/log."""
    log = folder / "log"
    with open(log, "wb") as out:
        running = subprocess.Popen(command, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    try:
        end = time.monotonic() + START_SECONDS
        while True:
            if running.poll() is not None or time.monotonic() > end:
                lines = log.read_text("utf-8", "replace").strip().splitlines()[-15:]
                raise Failed("%s does not start:\n    %s" % (name, "\n    ".join(lines)))
            try:
                ready()
                break
            except Failed:
                time.sleep(0.1)
        yield
    finally:
        running.terminate()
        try:
            running.wait(20)
        except subprocess.TimeoutExpired:
            running.kill()
            running.wait()
    errors = [line for line in log.read_text("utf-8", "replace").splitlines() if line.startswith("Traceback (most recent")]
    if errors:
        raise Failed("%s reported an internal error:\n    %s" % (name, log.read_text("utf-8", "replace").strip()[-1500:]))


def _environment(folder: Path, tree: Path) -> dict[str, str]:
    """Nothing from the caller's environment but PATH: no CYBERTRON_ or proxy setting gets through."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(folder), "LC_ALL": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join(str(tree / name) for name in ("common", "server", "programd")),
            "PYTHONDONTWRITEBYTECODE": "1"}


@contextlib.contextmanager
def on_free_port(start: Callable[[int], contextlib.AbstractContextManager]) -> Iterator[int]:
    """``start(port)`` with a free port, once more with another one when something else was quicker. Yields it."""
    with contextlib.ExitStack() as running:
        for last in (False, False, True):
            port = free_port()
            try:
                running.enter_context(start(port))
                break
            except Failed as exc:
                if last or "address already in use" not in str(exc).lower():
                    raise
        yield port


def model(tree: Path, folder: Path) -> contextlib.AbstractContextManager[int]:
    """scripts/mock_llm.py of ``tree``, the fake model both versions talk to. Yields its port."""
    folder.mkdir()
    script = str(tree / "scripts" / "mock_llm.py")
    return on_free_port(lambda port: process(
        "the fake model", [sys.executable, "-P", script, "--port", str(port), "--api-key", MODEL_KEY],
        _environment(folder, tree), folder, lambda: call(port, "GET", "/", seconds=2)))


def grid(tree: Path, data: Path, start: tuple[str, ...] = ("-m", "cybertron")) -> contextlib.AbstractContextManager[int]:
    """The control server of ``tree`` with a simulated grid on the folder ``data``. Yields its port. It runs
    no real command for its programs (CYBERTRON_FAKE_MCP stays off). ``start``: what Python runs."""
    folder = Path(tempfile.mkdtemp(prefix="run-", dir=data.parent))
    for name in ("etc", "run"):
        (folder / name).mkdir()
    env = _environment(folder, tree)
    env.update(CYBERTRON_FAKE="1", CYBERTRON_AUTH="none", CYBERTRON_ROOT=str(tree),
               CYBERTRON_ETC=str(folder / "etc"), CYBERTRON_RUN=str(folder / "run"), CYBERTRON_DATA=str(data),
               CYBERTRON_BIND="127.0.0.1")
    return on_free_port(lambda port: process(
        "the server", [sys.executable, "-P", *start], dict(env, CYBERTRON_PORT=str(port)), folder,
        lambda: call(port, "GET", "/api/auth", seconds=2)))


# --- what is stored and shown -----------------------------------------------------------------

def run_program(port: int, program: int, word: str) -> None:
    """One message with a tool call, until the program has used the tool, answered and is idle again."""
    call(port, "POST", "/api/programs/%d/messages" % program,
         {"text": '!tool shell_exec {"command": "echo %s"}\n!say answer-%s' % (word, word)})
    end = time.monotonic() + RUN_SECONDS
    while True:
        messages = call(port, "GET", "/api/programs/%d/messages?limit=500" % program)["messages"]
        answers = [m for m in messages if m["role"] == "assistant" and "answer-" + word in (m["content"] or "")]
        shown = call(port, "GET", "/api/programs/%d" % program)
        if answers and not answers[-1].get("streaming") and shown.get("program", shown)["status"] == "idle":
            break
        if time.monotonic() > end or (messages and messages[-1]["kind"] == "error"):
            raise Failed("a program does not run: %s" % json.dumps(messages[-1:])[:500])
        time.sleep(0.1)
    used = [m["tool"] for m in messages if m.get("tool") and word in (m["tool"].get("result") or "")]
    if not used or used[-1]["status"] != "ok":
        raise Failed("a program cannot use its tools: %s" % json.dumps([m.get("tool") for m in messages[-3:]])[:500])


def new_program(port: int, name: str, provider: int) -> int:
    made = call(port, "POST", "/api/programs", {"name": name, "role": "Role of " + name, "provider_id": provider})
    number = made.get("program", made)["id"]
    end = time.monotonic() + RUN_SECONDS
    while True:
        shown = call(port, "GET", "/api/programs/%d" % number)
        if shown.get("program", shown)["desktop"] == "running":
            return number
        if time.monotonic() > end:
            raise Failed("the desktop of a new program does not start")
        time.sleep(0.1)


def enter_key_again(port: int, tree: Path) -> None:
    """For a version that cannot decrypt secrets (it has no vault.py) on a database of one that encrypts them."""
    if not (tree / "server" / "cybertron" / "vault.py").exists():
        for entry in call(port, "GET", "/api/providers")["providers"]:
            call(port, "PUT", "/api/providers/%d" % entry["id"], {"api_key": MODEL_KEY})


def shared_notes(text: str, private_to: int) -> dict:
    return {"resources": [
        {"name": "Shared note", "kind": "note", "location": "somewhere", "notes": text, "env": {"SHARED_VALUE": "1"}},
        {"name": "Private note", "kind": "note", "location": "", "notes": text, "env": {}, "audience": [private_to]}]}


def create(port: int, model_port: int) -> None:
    """A grid from nothing. The second program is a restricted one: it asks before it acts, has no internet
    and may not see the private file and note."""
    made = call(port, "POST", "/api/providers", {
        "name": "Fake model", "base_url": "http://127.0.0.1:%d/v1" % model_port, "model": "mock-1",
        "api_key": MODEL_KEY, "is_default": True})
    provider = made.get("provider", made)["id"]
    numbers = []
    for name in ("First", "Second"):
        program = new_program(port, name, provider)
        numbers.append(program)
        call(port, "PUT", "/api/programs/%d/brain/NOTES.md" % program, {"content": "notes of %s\n" % name, "mode": "always"})
        call(port, "PUT", "/api/programs/%d/resources" % program, {"resources": [
            {"name": "Own note", "kind": "note", "location": "here", "notes": name, "env": {"OWN_VALUE": "2"}}]})
        call(port, "POST", "/api/programs/%d/routines" % program, {
            "name": "Nightly", "schedule": "0 3 * * *", "prompt": "Look around.", "enabled": False})
        run_program(port, program, "made-" + name.lower())
    call(port, "PUT", "/api/programs/%d" % numbers[1], {
        "approval_mode": "ask", "allowed_tools": ["file_write"], "allow_internet": False, "max_steps": 40,
        "model": "mock-1", "local_network": ["192.168.1.20:631"]})
    call(port, "PUT", "/api/brain/shared/SHARED.md", {"content": "shared, first text\n", "mode": "always"})
    call(port, "PUT", "/api/brain/shared/PRIVATE.md", {"content": "for the first program\n", "audience": numbers[:1]})
    call(port, "PUT", "/api/resources/shared", shared_notes("first", numbers[0]))


def change(port: int) -> None:
    """Step 2, with the new version: change what is there, add more of everything, stop all programs."""
    programs = call(port, "GET", "/api/programs")["programs"]
    first, second = programs[0]["id"], programs[1]["id"]
    provider = programs[0]["provider_id"]
    call(port, "PUT", "/api/programs/%d" % first, {"name": "First renamed", "role": "Another role"})
    call(port, "PUT", "/api/programs/%d" % second, {"max_steps": 30, "allowed_tools": ["file_write", "file_edit"]})
    call(port, "PUT", "/api/programs/%d/brain/NOTES.md" % first, {"content": "changed by the new version\n"})
    call(port, "PUT", "/api/programs/%d/brain/MORE.md" % first, {"content": "added by the new version\n"})
    call(port, "PUT", "/api/brain/shared/SHARED.md", {"content": "shared, second text\n"})
    call(port, "PUT", "/api/resources/shared", {"resources": shared_notes("second", first)["resources"] + [
        {"name": "New note", "kind": "note", "location": "", "notes": "added", "env": {}}]})
    call(port, "POST", "/api/programs/%d/routines" % second, {
        "name": "Weekly", "schedule": "0 4 * * 1", "prompt": "Look again.", "enabled": False})
    run_program(port, first, "new-first")
    # One that asks before anything leaves. Not the last one: the old version runs that, and this one would ask there.
    call(port, "PUT", "/api/programs/%d" % new_program(port, "Careful", provider), {"approval_mode": "outside"})
    third = new_program(port, "Third", provider)
    call(port, "PUT", "/api/programs/%d/brain/NOTES.md" % third, {"content": "notes of Third\n"})
    run_program(port, third, "new-third")
    # Program teams: a unit, one rule of each kind, a limit, and the confirmation that the restricted
    # second program needs.
    made = call(port, "POST", "/api/teams/changes", {"revision": call(port, "GET", "/api/teams")["revision"], "changes": [
        {"op": "unit.add", "name": "Team", "purpose": "Checks", "manager_id": first, "member_ids": [second, third]},
        {"op": "rule.add", "effect": "allow", "from": {"kind": "program", "id": third}, "to": {"kind": "program", "id": first},
         "kinds": ["task"]},
        {"op": "cut", "from": {"kind": "program", "id": second}, "to": {"kind": "program", "id": third}}]})
    call(port, "POST", "/api/teams/reach", {"pairs": [
        {"program_ids": pair["program_ids"], "fingerprint": pair["fingerprint"]} for pair in made["waiting"]]})
    call(port, "PUT", "/api/teams/settings", {"revision": made["revision"], "limits": {"hops": 5}})
    # Use GPU: a program that may ask for it, and GPU hours for the unit.
    call(port, "PUT", "/api/programs/%d" % third, {"host_gpu_tools": True})
    call(port, "PUT", "/api/gpu/units/%d" % made["created"]["unit_ids"][0], {"hours": 2.5})
    change_admin(port, first, provider)
    tidy(port)
    call(port, "POST", "/api/kill", {"on": True})


def change_admin(port: int, program: int, provider: int) -> None:
    """The admin power features (SPEC section 13): something in each of their tables and settings that needs no
    other computer. The older version knows none of them, and must not be disturbed."""
    at = "/api/admin/"
    call(port, "PUT", at + "recorder/settings", {"days": 20})
    call(port, "POST", at + "rules", {"text": "Never delete anything outside Projects"})
    call(port, "POST", at + "triggers", {"kind": "schedule", "name": "Morning", "task": "Look around.", "program_id": program,
                                         "config": {"schedule": "0 5 * * *"}})
    call(port, "PUT", at + "triggers/1", {"enabled": True})
    call(port, "POST", at + "scorecards/tasks", {"name": "Own", "kind": "writing", "task": "Say hello", "answer": "hello"})
    call(port, "POST", at + "scorecards/run", {"provider_id": provider, "model": "mock-1", "rounds": 1})
    call(port, "POST", at + "scorecards/stop", {})
    call(port, "PUT", at + "suggestions/settings", {"auto": True})
    call(port, "POST", at + "suggestions/review", {"program_id": program})
    call(port, "POST", at + "snapshots/%d" % program, {})


def tidy(port: int) -> None:
    """Settings > Storage, when this version has it: a clean-up of everything that can go, and then the empty space.
    What the older version makes of a shortened tool card and of a converted file is part of the check."""
    try:
        plan = call(port, "POST", "/api/storage/preview", {"days": {"details": 0, "pictures": 0, "attached": 0}})
    except Failed as exc:
        if " answered 404" in str(exc) or " answered 405" in str(exc):
            return
        raise
    call(port, "POST", "/api/storage/cleanup", {"plan": plan["plan"]})
    for what in ("clean-up", "compaction"):
        end = time.monotonic() + RUN_SECONDS
        while True:
            shown = call(port, "GET", "/api/storage")
            if not shown["job"] and not shown["owed"]:
                break
            if time.monotonic() > end:
                raise Failed("the %s does not end" % what)
            time.sleep(0.1)
        if what == "clean-up":
            call(port, "POST", "/api/storage/compact")
        elif shown["results"][-1]["outcome"] != "done" or not shown["database"]["converted"]:
            raise Failed("the empty space was not given back: %s" % json.dumps(shown["results"])[:500])


def view(port: int) -> dict[str, object]:
    """What the server shows, by name: only fields that every version has."""
    found: dict[str, object] = {"kill switch": call(port, "GET", "/api/state")["kill"]}

    def brain(path: str, owner: str) -> None:
        for entry in call(port, "GET", path)["files"]:
            if owner == "shared" or entry.get("scope", "program") == "program":
                text = call(port, "GET", "%s/%s" % (path, entry["name"]))["content"]
                found["brain file %s (%s)" % (entry["name"], owner)] = (text, entry["mode"], entry["enabled"],
                                                                        entry.get("audience"))

    def resources(path: str, owner: str) -> None:
        for entry in call(port, "GET", path)["resources"]:
            found["resource %s (%s)" % (entry["name"], owner)] = [entry.get(key) for key in (
                "kind", "location", "notes", "env_keys", "audience")]

    for entry in call(port, "GET", "/api/providers")["providers"]:
        found["provider %d" % entry["id"]] = [entry[key] for key in (
            "name", "protocol", "base_url", "model", "has_key", "is_default")]
    brain("/api/brain/shared", "shared")
    resources("/api/resources/shared", "shared")
    for program in call(port, "GET", "/api/programs")["programs"]:
        number = program["id"]
        path, owner = "/api/programs/%d" % number, "program %d" % number
        found[owner] = [program[key] for key in (
            "slug", "name", "role", "provider_id", "model", "paused", "approval_mode", "allowed_tools", "allow_sudo",
            "allow_internet", "local_network", "max_steps")]
        if program["approval_mode"] == "outside":       # a version that does not know it must show the stricter "ask"
            found[owner][6] = "ask"
        for entry in call(port, "GET", path + "/messages?limit=500")["messages"]:
            tool = entry.get("tool") or {}
            found["message %d (%s)" % (entry["id"], owner)] = [entry["role"], entry["kind"], entry["content"],
                                                               tool.get("name"), tool.get("status"), tool.get("result")]
        for entry in call(port, "GET", path + "/routines")["routines"]:
            found["routine %d (%s)" % (entry["id"], owner)] = [entry[key] for key in ("name", "schedule", "prompt", "enabled")]
        resources(path + "/resources", owner)
        brain(path + "/brain", owner)
    return found


def program_numbers(found: dict[str, object]) -> list[int]:
    return sorted(int(name.split()[1]) for name in found if name.startswith("program "))


def after_rollback(before: dict[str, object], after: dict[str, object]) -> dict[str, object]:
    """The database as it was, and the texts of the brain files as the new version left them."""
    expected = dict(before)
    owners = ["(shared)"] + ["(program %d)" % number for number in program_numbers(before)]
    for name, value in after.items():
        if name.startswith("brain file ") and name.endswith(tuple(owners)):
            settings = before[name][1:] if name in before else ("reference", True, None)       # a new file has the defaults
            expected[name] = (value[0], *settings)
    return expected


def expect(found: dict[str, object], expected: dict[str, object]) -> None:
    wrong = sorted("%s is %s" % (name, "missing" if name not in found else "different")
                   for name, value in expected.items() if name not in found or found[name] != value)
    if wrong:
        raise Failed("%s%s" % ("; ".join(wrong[:8]), "; and %d more" % (len(wrong) - 8) if len(wrong) > 8 else ""))


def copy_database(source: Path, target: Path) -> None:
    """One consistent file, whatever is still in the write-ahead log."""
    with contextlib.closing(sqlite3.connect(source)) as old, contextlib.closing(sqlite3.connect(target)) as new:
        old.backup(new)
        new.execute("PRAGMA journal_mode=DELETE")


def put_back(copy: Path, database: Path) -> None:
    for suffix in ("-wal", "-shm", ""):
        Path(str(database) + suffix).unlink(missing_ok=True)
    shutil.copyfile(copy, database)


# --- the check --------------------------------------------------------------------------------

@contextlib.contextmanager
def step(text: str, kind: type[Failed] = Failed) -> Iterator[None]:
    """Adds what was being done to the reason of a failure."""
    try:
        yield
    except (Failed, KeyError, IndexError, TypeError, sqlite3.Error) as exc:
        raise kind("%s: %s" % (text, exc if isinstance(exc, Failed) else repr(exc))) from exc


def compare(old: Path, new: Path, folder: Path) -> None:
    """Steps 1 to 5 for two unpacked versions. Raises Failed. ``folder`` is used for everything written."""
    data, fresh = folder / "data", folder / "fresh"
    data.mkdir(parents=True)
    fresh.mkdir()
    database, copy = data / "grid.db", folder / "copy.db"

    with contextlib.ExitStack() as running:
        with step("the fake model", NotChecked):
            model_port = running.enter_context(model(new, folder / "model"))
        with step("the old version on its own data", NotChecked), grid(old, data) as port:
            create(port, model_port)
            before = view(port)
        copy_database(database, copy)
        with step("the new version on the data of the old one"), grid(new, data) as port:
            expect(view(port), before)
            change(port)
            after = view(port)
        with step("the old version on the data of the new one"), grid(old, data) as port:
            expect(view(port), after)
            enter_key_again(port, old)
            call(port, "POST", "/api/kill", {"on": False})
            for number in (program_numbers(after)[0], program_numbers(after)[-1]):
                run_program(port, number, "old-again-%d" % number)
        with step("the old version after a rollback"):
            put_back(copy, database)
            with grid(old, data) as port:
                found, expected = view(port), after_rollback(before, after)
                expect(found, expected)
                if set(found) != set(expected):
                    raise Failed("the copy of the database was not used: %s" % "; ".join(sorted(set(found) - set(expected))[:5]))
                run_program(port, program_numbers(before)[0], "old-restored")
        with step("the new version from nothing"), grid(new, fresh) as port:
            create(port, model_port)
            made = view(port)
        with step("the old version on a grid the new one made"), grid(old, fresh) as port:
            expect(view(port), made)
            enter_key_again(port, old)
            run_program(port, new_program(port, "Later", call(port, "GET", "/api/providers")["providers"][0]["id"]), "old-later")


def check(repo: Path, new: str, tags: list[str], say: Callable[[str], None] = print) -> list[str]:
    """The tags whose version does not work with the data of the version at ``new``, each with the reason.
    Raises NotChecked when that cannot be told."""
    problems = []
    with tempfile.TemporaryDirectory(prefix="cybertron-compat-") as name:
        folder = Path(name)
        new_tree = unpack(repo, new, folder / "new") if tags else folder
        for tag in tags:
            try:
                compare(unpack(repo, tag, folder / tag / "tree"), new_tree, folder / tag / "grid")
            except NotChecked as exc:
                raise NotChecked("%s could not be checked. This says nothing about the new version yet: %s" % (tag, exc)) from exc
            except Failed as exc:
                problems.append("%s: %s" % (tag, exc))
                say("  %s FAILED: %s" % (tag, exc))
            else:
                say("  %s works with the data of the new version" % tag)
    return problems


def need_python() -> None:
    if sys.version_info < (3, 12):
        sys.exit("This needs Python 3.12 and aiohttp, like the tests. Use the interpreter of the repository's "
                 "virtual environment: .venv/bin/python %s ..." % os.path.relpath(sys.argv[0]))


def stop_everything_on_sigterm() -> None:
    """As with Ctrl-C: the test servers end too, and the temporary folder goes. Without this only this process ends."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))


def main(argv: list[str] | None = None) -> int:
    need_python()
    parser = argparse.ArgumentParser(description="Check that older releases work with the data of a newer version.")
    parser.add_argument("--new", default="HEAD", metavar="REF", help="commit or tag of the newer version (default HEAD)")
    parser.add_argument("--from", dest="oldest", metavar="X.Y.Z", help="oldest version to check (default: min_from of REF)")
    args = parser.parse_args(argv)
    try:
        commit = commit_of(REPO, args.new)
        tree = release.describe_tree(read_from(REPO, commit))
        version = tree.version
        oldest = args.oldest or read_limits(read_from(REPO, commit)(LIMITS_FILE))["min_from"]
        tags = earlier_tags(REPO, version, commit, oldest)
        # before the version is raised for the next release, the last one has the same
        tags += [tag for tag in release_tags(REPO, commit) if tag == "v" + version and commit_of(REPO, tag) != commit]
        tags = same_layout(REPO, tags, tree.layout, print)
        print("Version %s (commit %s) against %s" % (
            version, commit[:12], ", ".join(tags) or "nothing: its history has no release from %s on with its layout" % oldest))
        return 1 if check(REPO, commit, tags) else 0
    except (Failed, release.ReleaseError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    stop_everything_on_sigterm()
    sys.exit(main())
