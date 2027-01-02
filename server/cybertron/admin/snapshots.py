"""Snapshots of a program's files, and going back to one (SPEC section 13.3).

The files belong to the program and the store belongs to root, so the work is done by ``vm/cybertron-snapshot`` through
gridctl. The helper's store is the only truth: nothing about a snapshot is kept in the database, so the two can never
disagree. This module decides when a snapshot is taken, and keeps a program from working while its files go back.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

from .. import serialize
from ..api_util import ApiError, as_bool, as_int, as_str, json_response, read_json, require_program
from ..gridctl import GridctlError
from . import Feature, shell_judge

log = logging.getLogger("cybertron.admin.snapshots")

DEFAULT_MB, MIN_MB, MAX_MB = 2048, 100, 100_000
AGAIN_AFTER_S = 300.0           # within one run, before another step that can destroy something
STOP_WAIT_S = 30.0
CHECK_WAIT_S = 60.0             # a run at the start of the server waits this long for the look at the stores
RETRY_S = (60.0, 1800.0)        # finishing a restore that was cut off
AT_ONCE = 4
CHANGES, DESTROYS = 1, 2
RISK = {"file_write": CHANGES, "file_edit": CHANGES, "desktop_click": CHANGES, "desktop_type": CHANGES, "desktop_key": CHANGES,
        "desktop_launch": CHANGES, "gpu_artifact_fetch": CHANGES}
SHELL = ("shell_exec", "shell_background")
RESTORED = ("[Cybertron] The user has put the files in your home folder back to how they were at %s. Files you have made or changed since "
            "then may be gone or different. Look before you rely on them.")


def risk(name: str, args: dict, mcp: Any = None) -> int:
    """What a tool call can do to the files: 0, CHANGES or DESTROYS. What cannot be told counts as the worst."""
    if mcp is not None:
        return DESTROYS
    if name not in SHELL:
        return RISK.get(name, 0)
    judged = shell_judge.judge(str(args.get("command") or ""), str(args.get("cwd") or ""))
    if judged.unknown or any(effect.access == shell_judge.DELETE for effect in judged.effects):
        return DESTROYS
    return CHANGES if any(effect.access == shell_judge.CHANGE for effect in judged.effects) else 0


class Snapshots(Feature):
    name = "snapshots"

    def __init__(self, admin: Any):
        super().__init__(admin)
        self._last: dict[int, float] = {}               # run -> when its last automatic snapshot was taken or tried
        self._restoring: dict[int, asyncio.Event] = {}  # program -> set when it may work again
        self._results: dict[int, dict] = {}             # program -> how the last restore ended
        self._unfinished: dict[int, str] = {}           # program -> the restore that left a mixture of old and new files
        self._unknown: set[int] = set()                 # programs whose store did not answer: it could be unfinished, or going on
        self._parked: dict[int, int] = {}               # program -> runs in wait(): they work on nothing
        self._checked: asyncio.Event | None = None      # set when _unfinished is known

    # -- settings --------------------------------------------------------------------------------
    def settings(self) -> dict:
        kept = serialize.loads(self.db.get_setting("admin_snapshots"), {})
        kept = kept if isinstance(kept, dict) else {}
        size = kept.get("max_mb")
        return {"auto": kept.get("auto") is not False, "max_mb": size if type(size) is int and MIN_MB <= size <= MAX_MB else DEFAULT_MB}

    # -- life ------------------------------------------------------------------------------------
    async def start(self) -> None:
        self._checked = asyncio.Event()
        self.admin.spawn(self._finish_interrupted(), "snapshots-check")

    async def _finish_interrupted(self) -> None:
        """A restore that was cut off by a power failure left a mixture of old and new files. It is finished, and until
        then the program does not work with them."""
        gate = asyncio.Semaphore(AT_ONCE)

        async def look(program: dict) -> None:
            async with gate:
                await self._look(program)
        try:
            await asyncio.gather(*(look(p) for p in self.db.q("SELECT * FROM programs ORDER BY id")))
        finally:
            if self._checked is not None:
                self._checked.set()
        pause = RETRY_S[0]
        while True:
            for pid in list(self._unknown):
                program = self.db.one("SELECT * FROM programs WHERE id=?", (pid,))
                if program is None:
                    self._unknown.discard(pid)
                elif pid not in self._restoring:
                    await self._look(program)
            for pid in list(self._unfinished):
                self._finish(pid)
            await asyncio.sleep(pause)
            pause = min(RETRY_S[1], pause * 2) if self._unfinished else RETRY_S[0]

    async def _look(self, program: dict) -> None:
        """Is a restore of this program unfinished?"""
        try:
            number = (await self.ctx.gridctl.run("snapshot-list", program["slug"])).get("unfinished")
        except GridctlError as exc:
            log.warning("the snapshots of program %s could not be read: %s", program["id"], exc)
            self._unknown.add(program["id"])
            return
        self._unknown.discard(program["id"])
        if number:
            self._unfinished[program["id"]] = str(number)
        else:
            self._unfinished.pop(program["id"], None)

    def _finish(self, pid: int) -> bool:
        program = self.db.one("SELECT * FROM programs WHERE id=?", (pid,))
        if program is None:
            self._unfinished.pop(pid, None)
        elif pid not in self._restoring and self.admin.may_write() and not self._working(pid):
            self._begin(program, self._unfinished[pid], "")
            return True
        return False

    def program_deleted(self, program_id: int, slug: str) -> None:
        self._results.pop(program_id, None)             # gridctl program-delete removes the store
        self._unfinished.pop(program_id, None)
        self._unknown.discard(program_id)

    def run_ended(self, run: dict) -> None:
        self._last.pop(run.get("run_id"), None)

    async def wait(self, program_id: int) -> str:
        """Returns when no restore of this program is going on: "" when it may work, otherwise why not. Every run passes
        here before it does anything."""
        self._parked[program_id] = self._parked.get(program_id, 0) + 1
        try:
            if self._checked is not None and not self._checked.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._checked.wait(), CHECK_WAIT_S)
            if program_id in self._unknown and program_id not in self._restoring:
                program = self.db.one("SELECT * FROM programs WHERE id=?", (program_id,))
                if program is not None:
                    await self._look(program)
            if program_id in self._unfinished:
                self._finish(program_id)
            while (event := self._restoring.get(program_id)) is not None:
                await event.wait()
            if program_id in self._unfinished:
                return ("Going back to a snapshot was cut off, so the files of this program are a mixture of old and new, and finishing it did "
                        "not work. Open the Snapshots tab of this program and finish it, or go back to another snapshot.")
            if program_id in self._unknown:
                return ("The snapshots of this program could not be read, so it is not known whether going back to one is still under way. "
                        "Try again in a few minutes.")
            return ""
        finally:
            self._parked[program_id] -= 1
            if not self._parked[program_id]:
                del self._parked[program_id]

    # -- before something risky --------------------------------------------------------------------
    async def before_execute(self, program: dict, run: dict, name: str, args: dict, mcp: Any = None) -> str:
        level = risk(name, args, mcp)
        if not level or not self.settings()["auto"]:
            return ""
        last = self._last.get(run["run_id"])
        if last is not None and (level < DESTROYS or time.monotonic() - last < AGAIN_AFTER_S):
            return ""
        try:
            await self._make(program, "auto", "Before: %s" % _step(name, args, mcp, self.admin.redactor), run["run_id"])
        except GridctlError as exc:
            return "No automatic snapshot was made before this step: %s. What the program does now cannot be undone with one tap." % _plain(exc)
        finally:
            self._last[run["run_id"]] = time.monotonic()
        return ""

    async def _make(self, program: dict, kind: str, why: str, run_id: int | None = None) -> dict:
        facts = {"run_id": run_id, "program_id": program["id"], "why": why}
        try:
            made = await self.ctx.gridctl.run("snapshot-create", program["slug"], kind, self.settings()["max_mb"],
                                              stdin=json.dumps({"why": why, "run_id": run_id}))
        except GridctlError as exc:
            self.admin.note("snapshot", what="failed", text="No snapshot was made: %s" % _plain(exc), snapshot_id=None, size=0, error=_plain(exc), **facts)
            self._tell(program["id"])
            raise
        if not made.get("unchanged"):
            self.admin.note("snapshot", what="made", text="Snapshot made. %s" % why, snapshot_id=made["id"], size=made.get("added", 0), **facts)
            self._tell(program["id"])
        return made

    async def create(self, program_id: int, why: str, run_id: int | None = None) -> dict:
        """For the other features. Raises GridctlError."""
        return await self._make(self.db.one("SELECT * FROM programs WHERE id=?", (program_id,)), "auto", why, run_id)

    # -- going back --------------------------------------------------------------------------------
    def restoring(self) -> bool:
        return bool(self._restoring)

    def _working(self, program_id: int) -> bool:
        ask = getattr(self.ctx.runtime, "is_working", None)          # a runtime of a test may have no runs
        return bool(ask is not None and ask(program_id)) and program_id not in self._parked

    def _begin(self, program: dict, number: str, at: str, keep: bool = True) -> None:
        """From here on no run of the program gets further than its first question."""
        self._restoring[program["id"]] = asyncio.Event()
        self._results.pop(program["id"], None)
        self.admin.spawn(self._restore(program, number, at, keep), "snapshots-restore")
        self._tell(program["id"])

    async def _restore(self, program: dict, number: str, at: str, keep: bool) -> None:
        pid, asked = program["id"], False
        result = {"ok": False, "id": number, "text": "Going back was interrupted. Try again."}
        try:
            if self._working(pid):
                await self.ctx.runtime.stop(pid)
                deadline = time.monotonic() + STOP_WAIT_S
                while self._working(pid):
                    if time.monotonic() > deadline:
                        raise GridctlError("the program did not stop")
                    await asyncio.sleep(0.05)
            asked = True
            done = await self.ctx.gridctl.run("snapshot-restore", program["slug"], number, self.settings()["max_mb"], *(() if keep else ("without",)))
            self._unfinished.pop(pid, None)
            self._unknown.discard(pid)
            failed = int(done.get("failed") or 0)
            text = "The files are back as they were. %d written, %d removed." % (done.get("written", 0), done.get("deleted", 0))
            if failed:
                text += " %d could not be changed and were left as they are." % failed
            if done.get("aside"):
                text += " %d that could not be kept were moved aside; their names end in .before-going-back." % done["aside"]
            if done.get("desktop") == "off_beside_gpu":
                text += " The desktop stays off, because Use GPU is on and this program has sudo. Start it when you want it back."
            result = {"ok": True, "id": number, "safety": done.get("safety"), "failed": failed, "text": text}
            self.admin.note("snapshot", run_id=None, program_id=pid, snapshot_id=number, what="restored", text="Went back to a snapshot. %s" % text,
                            why="", size=0)
            self.admin.log("user", "snapshots.restored", {"program_id": pid, "snapshot": number, "safety": done.get("safety"), "failed": failed})
            self.ctx.runtime.tell(pid, "Your files were put back to the snapshot of %s." % (at or number), RESTORED % (at or number))
        except GridctlError as exc:
            if asked:
                await self._look(program)
            result["text"] = "The files could not be put back: %s." % _plain(exc)
            self.admin.note("snapshot", run_id=None, program_id=pid, snapshot_id=number, what="failed", text=result["text"], why="",
                            size=0)
        finally:
            self._results[pid] = result
            self._restoring.pop(pid).set()
            self._tell(pid)

    def _tell(self, program_id: int) -> None:
        self.ctx.events.publish("admin.snapshots", {"program_id": program_id})

    # -- routes ------------------------------------------------------------------------------------
    def routes(self, router: Any) -> None:
        router.add_get("/api/admin/snapshots", self.get_overview)
        router.add_put("/api/admin/snapshots/settings", self._settings)
        router.add_get(r"/api/admin/snapshots/{id:\d+}", self.get_snapshots)
        router.add_post(r"/api/admin/snapshots/{id:\d+}", self._create)
        router.add_get(r"/api/admin/snapshots/{id:\d+}/{snapshot:[0-9a-f-]{20}}/changes", self.get_changes)
        router.add_post(r"/api/admin/snapshots/{id:\d+}/{snapshot:[0-9a-f-]{20}}/restore", self._ask_restore)
        router.add_delete(r"/api/admin/snapshots/{id:\d+}/{snapshot:[0-9a-f-]{20}}", self._delete)

    async def _run(self, *args: Any) -> dict:
        try:
            return await self.ctx.gridctl.run(*args)
        except GridctlError as exc:
            raise ApiError(exc.status if exc.status == 409 else 502, _sentence(_plain(exc))) from None

    def _program(self, request: Any) -> dict:
        return require_program(request)

    async def get_overview(self, request: Any) -> Any:
        gate = asyncio.Semaphore(AT_ONCE)

        async def look(program: dict) -> dict:
            row = {"id": program["id"], "name": program["name"], "count": 0, "bytes": 0, "newest": None, "error": ""}
            async with gate:
                try:
                    found = await self.ctx.gridctl.run("snapshot-list", program["slug"])
                except GridctlError as exc:
                    return {**row, "error": _sentence(_plain(exc))}
            return {**row, "count": len(found["snapshots"]), "bytes": found["bytes"], "newest": (found["snapshots"] or [{}])[0].get("at")}
        rows = await asyncio.gather(*(look(p) for p in self.db.q("SELECT * FROM programs ORDER BY id")))
        return json_response({"settings": self.settings(), "limits": {"min_mb": MIN_MB, "max_mb": MAX_MB}, "programs": rows})

    async def _settings(self, request: Any) -> Any:
        body, now = await read_json(request), self.settings()
        new = {"auto": as_bool(body, "auto", default=now["auto"]), "max_mb": as_int(body, "max_mb", default=now["max_mb"], lo=MIN_MB, hi=MAX_MB)}
        if new != now:
            self.db.set_setting("admin_snapshots", json.dumps(new))
            self.admin.log("user", "snapshots.settings", new)
            self.ctx.events.publish("admin.snapshots", {"program_id": None})
        return json_response({"settings": new})

    async def get_snapshots(self, request: Any) -> Any:
        program = self._program(request)
        pid = program["id"]
        about = {"settings": self.settings(), "restoring": pid in self._restoring, "result": self._results.get(pid), "working": self._working(pid)}
        if about["restoring"]:                  # the helper is busy, and the answer would wait for it
            return json_response({**about, "snapshots": None, "bytes": 0, "unfinished": None})
        return json_response({**about, **await self._run("snapshot-list", program["slug"])})

    def _free(self, program: dict) -> None:
        if program["id"] in self._restoring:
            raise ApiError(409, "The files of this program are being put back right now. Wait until that is done.")

    async def _create(self, request: Any) -> Any:
        program = self._program(request)
        body = await read_json(request, allow_empty=True)
        self._free(program)
        name = as_str(body, "name", default="", max_len=100).strip()
        try:
            made = await self._make(program, "manual", name or "Made by you")
        except GridctlError as exc:
            raise ApiError(exc.status if exc.status == 409 else 502, _sentence(_plain(exc))) from None
        self.admin.log("user", "snapshots.made", {"program_id": program["id"], "snapshot": made["id"]})
        return json_response({"snapshot": made}, status=201)

    async def get_changes(self, request: Any) -> Any:
        program = self._program(request)
        self._free(program)
        return json_response({**await self._run("snapshot-compare", program["slug"], request.match_info["snapshot"]),
                              "working": self._working(program["id"])})

    async def _ask_restore(self, request: Any) -> Any:
        program, number = self._program(request), request.match_info["snapshot"]
        body = await read_json(request, allow_empty=True)
        stop, keep = as_bool(body, "stop", default=False), as_bool(body, "keep", default=True)
        self._free(program)
        found = next((s for s in (await self._run("snapshot-list", program["slug"]))["snapshots"] if s["id"] == number), None)
        if found is None:
            raise ApiError(404, "This snapshot no longer exists.")
        reason = self.admin.may_start()
        if reason and not getattr(self.ctx.runtime, "kill", False):         # with the kill switch on, going back is welcome
            raise ApiError(409, reason)
        self._free(program)                     # another request may have been faster
        if self._working(program["id"]) and not stop:
            raise ApiError(409, "This program is working right now. Stop it first, or choose to stop it and go back.", code="working")
        self.admin.log("user", "snapshots.restore", {"program_id": program["id"], "snapshot": number, "keep": keep})
        self._begin(program, number, found["at"], keep)
        return json_response({"restoring": True}, status=202)

    async def _delete(self, request: Any) -> Any:
        program, number = self._program(request), request.match_info["snapshot"]
        self._free(program)
        await self._run("snapshot-delete", program["slug"], number)
        self.admin.note("snapshot", run_id=None, program_id=program["id"], snapshot_id=number, what="deleted", text="Snapshot deleted",
                        why="", size=0)
        self.admin.log("user", "snapshots.deleted", {"program_id": program["id"], "snapshot": number})
        self._tell(program["id"])
        return json_response({"ok": True})


def _plain(exc: GridctlError) -> str:
    """The reason alone, without the name of the helper and of its command."""
    text = str(exc)
    return (text.split(" failed: ", 1)[1] if text.startswith("gridctl ") and " failed: " in text else text).rstrip(".")


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:] + "."


def _step(name: str, args: dict, mcp: Any, redactor: Any) -> str:
    if mcp is not None:
        return "a tool of %s" % mcp.resource_name
    what = {"file_write": "writing %s", "file_edit": "changing %s", "gpu_artifact_fetch": "copying a GPU result to %s"}.get(name)
    if what:
        return redactor.text(what % str(args.get("path") or "a file"))[:200]
    if name in SHELL:
        return redactor.text("the command " + " ".join(str(args.get("command") or "").split()))[:200]
    return "using the desktop"
