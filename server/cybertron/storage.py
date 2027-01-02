"""Settings > Storage: what takes up space, cleaning up, and giving empty space back to the disk (SPEC 4.6).

SQLite keeps the space of deleted data inside its file. Giving it back is the work of a process of its own
(storage_shrink.py), because it would stop the event loop, and because it can be ended at any moment there:

* **steps**: small ones, while no program works. For a file that is in incremental mode, which a new one is.
* **full**: once for each older file, started by the user only. SQLite holds the write lock while it copies, so
  nothing else may write (``maintenance``). If something must all the same, the copying is ended, not the write.
* **finish**: after a full run the write-ahead file is as large as the database. It is copied back while programs
  work. Until it is small again (``owed``) no upgrade starts: a rollback would have to read all of it.

One job at a time. Jobs are only in memory: a restart ends them, and what they have done until then stays done.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import secret_guard, storage_data as data
from .api_util import ApiError
from .gridctl import UPGRADE_RUNNING, GridctlError
from .storage_limit import ToolLimit

log = logging.getLogger("cybertron.storage")

MIB = 1024 * 1024
HELPER = Path(__file__).with_name("storage_shrink.py")

COPYING = "Cybertron is tidying its data file. This takes a few minutes. You can stop it in Settings > Storage."
STILL_TIDYING = "Cybertron is still tidying its data file. Try again later; Settings > Storage shows how far it is."
JOB_RUNNING = "Cybertron is still working on its data. Try again when that has finished."
COUNTING = "Cybertron is still measuring. Try again in a moment."
WRITING_ENV = "Cybertron is writing the settings of a program. Try again in a moment."
SECRETS_LOCKED = ("The stored API keys and passwords cannot be read at the moment, so the details of tool steps cannot be checked "
                  "for them before they are shortened. Look at Settings > Stored secrets, or leave the details out.")
PLAN_GONE = "The numbers have changed in the meantime. Look at them again."

IDLE_SECONDS = 60.0                 # between two looks at whether there is something to give back
FAILED_PAUSE = 3600.0               # an automatic run that gave nothing back is not repeated before this
PLAN_SECONDS = 600.0
BATCH_BYTES = 8 * MIB               # pictures emptied in one transaction: SQLite reads each one once to free it
BATCH_PAUSE = 0.02


@dataclass
class Job:
    kind: str                       # compact | cleanup | limit
    mode: str = ""                  # of a compaction: steps | full | finish
    phase: str = "starting"         # removing | steps | copying | finishing
    automatic: bool = False
    before_upgrade: bool = False
    done: int = 0
    total: int = 0
    stop: str = ""                  # why it has to end: user | busy | upgrade | write | time | closing
    id: str = field(default_factory=lambda: secrets.token_hex(6))
    started: float = field(default_factory=time.monotonic)

    def public(self) -> dict:
        return {"id": self.id, "kind": self.kind, "mode": self.mode, "phase": self.phase, "automatic": self.automatic,
                "done": self.done, "total": self.total, "seconds": round(time.monotonic() - self.started),
                "stoppable": self.phase != "finishing", "stopping": bool(self.stop)}


@dataclass
class Plan:
    kind: str                       # cleanup | limit
    parts: list[data.Part]
    choice: dict                    # days for each kind of thing, or {"limit_mb": n}
    programs: list[int] | None      # None = all
    id: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    made: float = field(default_factory=time.monotonic)


class Helper:
    """storage_shrink.py at work. ``kill`` may be called from any thread."""

    def __init__(self, argv: list[str]):
        loop = asyncio.get_running_loop()
        self.lines: asyncio.Queue = asyncio.Queue()
        # Its stdin is never written to: when this process ends, it is closed, and the helper ends too.
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        cwd="/", env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"})

        def read() -> None:
            assert self.process.stdout is not None
            for raw in self.process.stdout:
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(line, dict):
                    self._put(loop, line)
            self.process.wait()
            self._put(loop, None)

        self.thread = threading.Thread(target=read, name="cybertron-storage-helper", daemon=True)
        try:
            self.thread.start()
        except RuntimeError:        # no more threads
            self.kill()
            self.process.wait()
            raise

    def _put(self, loop: asyncio.AbstractEventLoop, line: dict | None) -> None:
        try:
            loop.call_soon_threadsafe(self.lines.put_nowait, line)
        except RuntimeError:        # the loop is closed
            pass

    def kill(self) -> None:
        try:
            self.process.kill()
        except OSError:
            pass

    async def ended(self) -> None:
        await asyncio.to_thread(self.thread.join)
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe is not None:
                pipe.close()


def size_text(number: int) -> str:
    """As the page writes it (web/js/dom.js, ``size``)."""
    value, unit = float(max(number, 0)), "B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 999.5 or unit == "TB":
            break
        value /= 1000
    whole = unit in ("B", "KB") or value >= 99.5
    return "%g %s" % (math.floor(value + 0.5) if whole else math.floor(value * 10 + 0.5) / 10, unit)


def _names(programs: list[dict]) -> str:
    names = [str(program["name"]) for program in programs]
    return names[0] if len(names) == 1 else "%s and %s" % (", ".join(names[:-1]), names[-1])


class Storage:
    """``ctx.storage``. The attributes with limits are replaced in tests."""

    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.db = ctx.db
        self.data_dir = Path(ctx.data_dir)
        self.worth = {"steps": 64 * MIB, "full": 256 * MIB}     # less empty space than this is not worth a run
        self.seconds = {"steps": 600.0, "full": 1800.0, "finish": 1800.0, "upgrade": 180.0}
        self.keep_free = 128 * MIB
        self.spare = 256 * MIB
        self.finish_pauses = (60.0, 120.0, 300.0, 600.0)        # between the attempts to finish; then the server does it
        self.look_seconds = 1.0
        self.env_wait = 10.0
        self.python = sys.executable
        self.disk: Callable[[], dict] = lambda: data.disk(self.data_dir)

        self.auto = self.db.get_setting("storage_auto_compact", "1") != "0"
        self.limit = ToolLimit(self)
        self.measured: dict | None = None
        self.measure_error = ""
        self.results: list[dict] = []           # of the last job, and of what followed from it
        self.job: Job | None = None
        self._plans: dict[str, Plan] = {}
        self._copying = False                   # the gate: nothing may be written
        self._helper: Helper | None = None
        self._readers: set[data.Reader] = set()
        self._measuring: asyncio.Task | None = None
        self._task: asyncio.Task | None = None
        self._idle: asyncio.Task | None = None
        self._quiet = 0
        self._not_before = 0.0
        self._closing = False

    # -- state -----------------------------------------------------------------------------------
    def maintenance(self) -> str:
        return COPYING if self._copying else ""

    def owed(self) -> bool:
        """The write-ahead file is large and has to be copied back. The one sign for it, everywhere."""
        return self.db.wal_large()

    @property
    def measuring(self) -> bool:
        return self._measuring is not None and not self._measuring.done()

    def _upgrade(self) -> str:
        """"" | "waiting" | "active"."""
        updates = getattr(self.ctx, "updates", None)
        if updates is None or not updates.hold():
            return ""
        return "active" if updates.active() else "waiting"

    def _busy(self) -> list[dict]:
        runtime = self.ctx.runtime
        return runtime.busy_programs() if runtime is not None else []

    def _refuse_during_upgrade(self) -> str:
        return {"": "", "active": UPGRADE_RUNNING, "waiting": "An upgrade is waiting to start. Try again when it has finished."}[self._upgrade()]

    def space_needed(self, mode: str, space: dict) -> int:
        """Bytes that are missing on the disk; 0 when there are enough. A write-ahead file that is there already
        is written into again."""
        free = self.disk()["free_bytes"]
        if free is None:
            return 0
        if mode == "steps":
            need = self.spare
        else:
            need = int(2.2 * (space["bytes"] - space["free_bytes"])) + self.spare - space["wal_bytes"]
        return max(need - free, 0)

    def why_not(self, mode: str, *, for_upgrade: bool = False, for_page: bool = False) -> str:
        """Why empty space cannot be given back now, in words for the page; "" when it can. ``for_page``: a
        measurement does not count, because pressing the button ends it."""
        upgrade = self._upgrade()
        if upgrade == "active" or (upgrade and not for_upgrade):
            return self._refuse_during_upgrade()
        if self._closing or self.job is not None:
            return JOB_RUNNING
        if self.owed():
            return STILL_TIDYING
        if self._readers and not for_page:
            return COUNTING
        if mode == "full" and not for_page and self._writes_follow():
            return WRITING_ENV
        review = getattr(self.ctx, "review", None)
        if review is not None and review.imports_running():
            return "Brain files are being imported. Try again when that has finished."
        admin = getattr(self.ctx, "admin", None)
        if admin is not None and admin.busy():
            return admin.busy()
        busy = self._busy()
        if busy:
            return "%s %s unfinished work (working, waiting for your answer, or paused). Try again when %s finished." % (
                _names(busy), *(("has", "it has") if len(busy) == 1 else ("have", "they have")))
        queued = self.ctx.runtime.queued_programs() if self.ctx.runtime is not None else []
        if queued:
            return "A message is waiting for %s. Try again when it has been answered." % _names(queued)
        missing = self.space_needed(mode, self.db.space())
        if missing:
            return "%s more free disk space is needed for this. Cleaning up first makes the need smaller." % size_text(missing)
        return ""

    def _writes_follow(self) -> bool:
        """Root is writing an env file, or doing something with the key of the stored secrets, and the result is stored in
        the database afterwards. That would end the copying."""
        keeper = getattr(self.ctx, "secrets", None)
        return bool(getattr(self.ctx, "env_writing", None)) or (keeper is not None and keeper.working())

    async def _env_written(self) -> None:
        until = time.monotonic() + self.env_wait
        while self._writes_follow() and time.monotonic() < until:
            await asyncio.sleep(0.05)

    def status_of_database(self) -> dict:
        space = self.db.space()
        mode = "steps" if space["converted"] else "full"
        return {**space, "mode": mode, "worth_it": space["free_bytes"] >= self.worth[mode]}

    def status(self) -> dict:
        database = self.status_of_database()
        busy_reason = self._refuse_during_upgrade() or (JOB_RUNNING if self.job is not None else "")
        measure_reason = busy_reason if self.job is None or self.job.kind == "compact" else ""
        return {
            "database": database,
            "disk": self.disk(), "copies": data.copies(self.data_dir),
            "measured": self.measured, "measuring": self.measuring, "measure_error": self.measure_error,
            "settings": {"auto": self.auto, "limit": self.limit.on, "limit_mb": self.limit.megabytes},
            "job": self.job.public() if self.job is not None else None,
            "owed": self.owed(), "results": self.results,
            "cannot": {"measure": measure_reason, "cleanup": busy_reason, "limit": busy_reason,
                       "compact": self.why_not(database["mode"], for_page=True)},
        }

    # -- lifecycle -------------------------------------------------------------------------------
    def start(self) -> None:
        """Nothing is measured, cleaned or compacted at a start. Only a write-ahead file that was left behind is
        copied back in the background."""
        self._idle = asyncio.get_running_loop().create_task(self._watch_idle(), name="cybertron-storage")
        if not self._finish_what_is_left():
            self.db.autocheckpoint()        # the start may have switched it off for a file that is small by now

    async def close(self) -> None:
        """Before the database is closed: afterwards no other connection to it is open."""
        self._closing = True
        if self.job is not None:
            self.job.stop = "closing"
        helper = self._helper
        if helper is not None:
            helper.kill()
        for reader in list(self._readers):
            reader.stop()
        tasks = [task for task in (self._idle, self._task, self._measuring) if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if helper is not None:
            await helper.ended()
        for _ in range(200):            # threads that are still reading notice it at their next row
            if not self._readers:
                break
            await asyncio.sleep(0.05)
        self._open_gate()
        self.job = None

    async def _watch_idle(self) -> None:
        while True:
            await asyncio.sleep(IDLE_SECONDS)
            try:
                self.look_idle()
            except Exception:
                log.exception("looking for empty space failed")

    def look_idle(self) -> None:
        """Once a minute: two numbers are read. Two quiet looks in a row start the small steps, never a full run."""
        if self._finish_what_is_left():
            return
        space = self.db.space() if self.auto and self.job is None else None
        if (space is None or not space["converted"] or space["free_bytes"] < self.worth["steps"]
                or time.monotonic() < self._not_before or self.why_not("steps")):
            self._quiet = 0
            return
        self._quiet += 1
        if self._quiet >= 2:
            self._quiet = 0
            self._begin_compact("steps", automatic=True)

    def _finish_what_is_left(self) -> bool:
        if not self.owed() or self.job is not None or self._closing:
            return False
        self.db.autocheckpoint(0)
        self._begin(Job("compact", "finish", "finishing", automatic=True), self._run_finish)
        return True

    def _begin(self, job: Job, run: Callable[[Job], Any], follows: bool = False) -> None:
        self.job = job
        if not job.automatic and not follows:
            self.results = []
        self._task = asyncio.get_running_loop().create_task(self._run(job, run), name="cybertron-storage-job")

    async def _run(self, job: Job, run: Callable[[Job], Any]) -> None:
        result: dict = {}
        try:
            result = await run(job)
            if result.get("compact"):       # _after_removal goes on with it
                await self._env_written()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("the storage job %s failed", job.kind)
            result = {"outcome": "failed"}
        finally:
            self._open_gate()
            if self.job is job:
                self.job = None
        result = {"kind": job.kind, "id": job.id, "automatic": job.automatic, **result}
        self.results = [r for r in self.results if r["kind"] != job.kind] + [result]
        if job.kind != "compact":
            try:
                self._after_removal(result)
            except Exception:
                log.exception("what follows a clean-up failed")
        self.ctx.events.publish("storage.updated", {"programs": result.get("programs") or []})
        updates = getattr(self.ctx, "updates", None)
        if updates is not None:
            updates.poke()              # an upgrade may be waiting for this

    def stop(self) -> None:
        job = self.job
        if self._upgrade() == "active":
            raise ApiError(409, UPGRADE_RUNNING)
        if job is None:
            raise ApiError(409, "Nothing is running that could be stopped.")
        if job.phase == "finishing":
            raise ApiError(409, "This is the last part. It cannot be stopped, and it is in nobody's way.")
        self._end(job, "user")

    def _end(self, job: Job, why: str) -> None:
        job.stop = job.stop or why
        if self._helper is not None:
            self._helper.kill()

    def upgrade_begins(self) -> None:
        """An upgrade was asked for. What is still going on ends now, and not at the next look."""
        if self.job is not None and self.job.phase != "finishing":
            self._end(self.job, "upgrade")

    # -- measuring -------------------------------------------------------------------------------
    def measure(self) -> None:
        reason = self.status()["cannot"]["measure"]
        if reason:
            raise ApiError(409, reason)
        if not self.measuring:
            self._measuring = asyncio.get_running_loop().create_task(self._measure(), name="cybertron-storage-measure")

    async def _measure(self) -> None:
        self.measure_error = ""
        homes = asyncio.ensure_future(self._homes())
        try:
            found = await self.read(lambda reader: data.measure(reader, self.data_dir))
            sizes, found["homes_error"] = await homes
            for program in found["programs"]:
                program["home"] = sizes.get(program["slug"])
            self.measured = found
        except data.Stopped:
            pass
        except (sqlite3.Error, OSError):
            log.exception("measuring failed")
            self.measure_error = "The sizes could not be measured. Try again."
        finally:
            if not homes.done():
                homes.cancel()
            await asyncio.gather(homes, return_exceptions=True)

    async def _homes(self) -> tuple[dict, str]:
        """Only root can look into the home folders. The page shows the rest without them."""
        try:
            found = (await self.ctx.gridctl.run("storage-usage")).get("programs")
        except GridctlError as exc:
            log.warning("the home folders could not be measured: %s", exc)
            return {}, "The home folders could not be measured."
        out = {}
        for slug, sizes in found.items() if isinstance(found, dict) else ():
            if isinstance(sizes, dict):
                number = {name: sizes[name] if isinstance(sizes.get(name), int) else 0 for name in ("home", "browser", "inbox", "temp")}
                out[slug] = {**number, "more": sizes.get("more") is True}
        return out, ""

    async def read(self, work: Callable[[data.Reader], Any]) -> Any:
        """``work`` in a worker thread, with a connection that cannot write. Ends when an upgrade wants to start."""
        reader = data.Reader(self.db.path)

        def run() -> Any:
            with reader:
                return work(reader)

        self._readers.add(reader)
        thread = asyncio.ensure_future(asyncio.to_thread(run))
        try:
            while not (await asyncio.wait({thread}, timeout=self.look_seconds))[0]:
                if self._upgrade():
                    reader.stop()
            return thread.result()
        finally:
            if thread.done():
                self._readers.discard(reader)
            else:                       # this task was cancelled, and the thread goes on until its next row
                reader.stop()
                thread.add_done_callback(lambda done: (self._readers.discard(reader), done.cancelled() or done.exception()))

    # -- giving empty space back -----------------------------------------------------------------
    async def compact(self) -> None:
        """Asked for by the user. A small gain is no reason to refuse."""
        if self.measuring and self.job is None:
            for reader in list(self._readers):      # only numbers for the page, which asks for them again
                reader.stop()
            await asyncio.wait({self._measuring}, timeout=10)
        mode = "steps" if self.db.space()["converted"] else "full"
        if mode == "full":
            await self._env_written()
        reason = self.why_not(mode)
        if reason:
            raise ApiError(409, reason)
        self._begin_compact(mode)

    def _begin_compact(self, mode: str, *, automatic: bool = False, before_upgrade: bool = False, follows: bool = False) -> None:
        """Nothing is awaited between ``why_not`` and this. ``follows``: the result of the clean-up stays on the page."""
        if mode == "full":
            self.db.autocheckpoint(0)
            self._close_gate()              # before the helper exists
            self._begin(Job("compact", mode, "copying", automatic), self._run_full, follows)
        else:
            self._begin(Job("compact", mode, "steps", automatic, before_upgrade), self._run_steps, follows)

    def _close_gate(self) -> None:
        self._copying = True
        self.ctx.audit.hold()
        self.db.before_write = self._give_way

    def _give_way(self) -> None:
        """Something has to be written, for example by the kill switch. Called in the thread that writes."""
        job, helper = self.job, self._helper
        if job is not None:
            job.stop = job.stop or "write"
        if helper is not None:
            helper.kill()

    def _open_gate(self) -> None:
        if not self._copying:
            return
        self._copying = False
        self.db.before_write = None
        self.ctx.audit.release()
        if self._closing:
            return                          # Admin.close writes what it holds
        runtime = self.ctx.runtime
        for what in (getattr(getattr(self.ctx, "admin", None), "maintenance_over", None),
                     getattr(getattr(self.ctx, "mcp", None), "save_later", None), getattr(runtime, "start_queued", None),
                     getattr(getattr(runtime, "scheduler", None), "poke", None)):
            if what is not None:
                try:
                    what()
                except Exception:
                    log.exception("going on after the data file was copied failed")

    def _must_end(self, job: Job) -> str:
        upgrade = self._upgrade()
        if job.phase == "finishing":
            return "upgrade" if upgrade == "active" else ""
        if job.before_upgrade:
            if upgrade != "waiting":
                return "upgrade"
        elif upgrade:
            return "upgrade"
        return "busy" if job.mode == "steps" and self._busy() else ""

    async def _help(self, job: Job, mode: str, seconds: float) -> dict:
        """Run the helper and watch over it. Its last line; without one it was ended."""
        if job.stop:
            return {}
        answer: dict = {}
        try:
            helper = self._helper = Helper([
                self.python, "-I", str(HELPER), self.db.path, mode, str(self.data_dir / "storage-tmp"), str(seconds + 5), str(self.keep_free)])
        except (OSError, RuntimeError):
            log.exception("the process that gives empty space back could not be started")
            return {}
        until, looked = time.monotonic() + seconds, time.monotonic()
        try:
            if job.stop:                # by a write in another thread, before there was something to end
                helper.kill()
            while True:
                try:
                    line = await asyncio.wait_for(helper.lines.get(), self.look_seconds)
                except asyncio.TimeoutError:
                    line = {}
                if line is None:
                    break
                if "end" in line:
                    answer = line
                elif "total" in line:
                    job.done, job.total = line["done"], line["total"]
                now = time.monotonic()
                if now - looked >= self.look_seconds:
                    looked = now
                    why = self._must_end(job) or ("time" if now >= until else "")
                    if why:
                        job.stop = job.stop or why
                        helper.kill()
        finally:
            helper.kill()
            await asyncio.shield(helper.ended())
            self._helper = None
        if answer.get("detail"):
            log.warning("giving empty space back (%s): %s: %s", mode, answer["end"], answer["detail"])
        return answer

    @staticmethod
    def _outcome(job: Job, answer: dict) -> str:
        """done | stopped | busy | upgrade | write | time | space | reader | failed"""
        end = answer.get("end")
        if end in ("done", "committed"):
            return "done"
        if job.stop:
            return "stopped" if job.stop == "user" else job.stop
        return end if end in ("time", "space", "reader") else "failed"

    def _report(self, job: Job, outcome: str, before: dict) -> dict:
        """One audit entry, which is also the write after which the write-ahead file gets small."""
        after = self.db.space()
        facts = {"mode": job.mode, "outcome": outcome, "bytes_before": before["bytes"], "bytes_after": after["bytes"],
                 "seconds": round(time.monotonic() - job.started, 1)}
        self.ctx.audit.log("system" if job.automatic else "user", "storage.compact", {
            **facts, **({"before_upgrade": True} if job.before_upgrade else {})})
        return {**facts, "freed": max(before["bytes"] - after["bytes"], 0), "before_upgrade": job.before_upgrade}

    async def _run_steps(self, job: Job) -> dict:
        before = self.db.space()
        answer = await self._help(job, "steps", self.seconds["upgrade" if job.before_upgrade else "steps"])
        result = self._report(job, self._outcome(job, answer), before)
        if job.automatic and (not result["freed"] or result["outcome"] == "failed"):
            self._not_before = time.monotonic() + FAILED_PAUSE
        return result

    async def _run_full(self, job: Job) -> dict:
        before, encrypted = self.db.space(), self.db.vault.state == "ready"
        try:
            answer = await self._help(job, "full", self.seconds["full"])
        finally:
            self._open_gate()               # the helper has ended: everything works again
        outcome = self._outcome(job, answer)
        if outcome != "done" and self.db.space()["converted"] and not before["converted"]:
            outcome = "done"                # it was ended after the copy had been taken over
        job.phase = "finishing"
        result = self._report(job, outcome, before)
        if outcome == "done" and encrypted:
            self.db.vault.written_anew()
        await self._finish(job)             # always: a copy that was ended can have left a large file too
        if outcome == "done" and encrypted and not self.owed():
            self.db.vault.clean()           # only the log is left to empty; if that fails, Keeper does it
        result["bytes_after"] = self.db.space()["bytes"]
        result["seconds"] = round(time.monotonic() - job.started, 1)
        return result

    async def _run_finish(self, job: Job) -> dict:
        before = self.db.space()
        await self._finish(job)
        return self._report(job, "failed" if self.owed() else "done", before)

    async def _finish(self, job: Job) -> None:
        """Copy the write-ahead file back, until it is small. Programs work meanwhile."""
        job.phase = "finishing"
        attempts = 0
        while True:
            while self._upgrade() == "active":
                await asyncio.sleep(self.look_seconds)      # that attempt could not run, so it does not count
            job.stop = ""
            await self._help(job, "finish", self.seconds["finish"])
            self.db.small_write()
            if not self.owed():
                break
            if job.stop == "upgrade":
                continue
            if attempts >= len(self.finish_pauses):
                await self._finish_here()
                break
            await asyncio.sleep(self.finish_pauses[attempts])
            attempts += 1
        self.db.autocheckpoint()

    async def _finish_here(self) -> None:
        """The helper has failed every time. The same on a connection of the server, in a thread: it blocks
        nobody, but cannot be ended. If that fails as well, SQLite copies inside the next write of the server, and
        everything stands still for as long as that takes. A file that grows without end would be worse."""
        def copy() -> None:
            conn = sqlite3.connect(self.db.path, isolation_level=None, timeout=0)
            try:
                conn.execute("PRAGMA wal_autocheckpoint=0")
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
            finally:
                conn.close()

        try:
            await asyncio.to_thread(copy)
            self.db.small_write()
        except sqlite3.Error:
            log.exception("copying the write-ahead file back failed")
        self.ctx.audit.log("system", "storage.finish_failed", {"wal_bytes": self.db.wal_bytes(), "left": self.owed()})

    # -- before the backup of an upgrade (api_update.py) -----------------------------------------
    def due_before_upgrade(self) -> bool:
        """Would small steps make the backup smaller?"""
        if not self.auto or self.owed():
            return False
        space = self.db.space()
        return space["converted"] and space["free_bytes"] >= self.worth["steps"]

    def begin_before_upgrade(self) -> bool:
        if not self.due_before_upgrade() or self.why_not("steps", for_upgrade=True):
            return False
        self._begin_compact("steps", automatic=True, before_upgrade=True)
        return True

    # -- cleaning up -----------------------------------------------------------------------------
    async def preview(self, days: dict[str, int], programs: list[int] | None) -> dict:
        """What a clean-up would take away. ``days``: how old it has to be, for each kind of thing."""
        before = {what: data.cutoff(number) for what, number in days.items()}

        def count(reader: data.Reader, ids: list[int]) -> list[data.Part]:
            return [part for program_id in ids for what in before
                    if (part := data.plan_by_age(reader, program_id, what, before[what])) is not None]
        return await self._preview(Plan("cleanup", [], dict(days), programs), count)

    async def preview_limit(self, megabytes: int) -> dict:
        def count(reader: data.Reader, ids: list[int]) -> list[data.Part]:
            return [part for program_id in ids if (part := self.limit.plan(reader, program_id, megabytes)) is not None]
        return await self._preview(Plan("limit", [], {"limit_mb": megabytes}, None), count)

    def cannot_shorten(self) -> str:
        return SECRETS_LOCKED if self.db.vault.state == "locked" else ""

    async def _preview(self, plan: Plan, count: Callable[[data.Reader, list[int]], list[data.Part]]) -> dict:
        reason = self.status()["cannot"]["cleanup"] or (self.cannot_shorten() if plan.kind == "limit" or "details" in plan.choice else "")
        if reason:
            raise ApiError(409, reason)
        names = {row["id"]: row["name"] or row["slug"] for row in self.db.q("SELECT id, name, slug FROM programs ORDER BY COALESCE(position, id), id")}
        ids = [i for i in names if plan.programs is None or i in plan.programs]
        try:
            plan.parts = await self.read(lambda reader: count(reader, ids))
        except data.Stopped:
            raise ApiError(409, self._refuse_during_upgrade() or JOB_RUNNING)
        except sqlite3.Error:
            log.exception("the preview failed")
            raise ApiError(500, "It could not be worked out how much can be removed. Try again.")
        if not all(data.witness_ok(self.db.q, part) for part in plan.parts):
            raise ApiError(409, PLAN_GONE, code="plan_gone")
        self._plans = {key: old for key, old in self._plans.items() if time.monotonic() - old.made < PLAN_SECONDS}
        self._plans[plan.id] = plan
        busy = {program["id"] for program in self._busy()}
        return {"plan": plan.id, "kind": plan.kind, "choice": plan.choice, "totals": self._totals(plan.parts),
                "bytes": sum(part.bytes for part in plan.parts),
                "programs": [{"id": i, "name": names[i], "busy": i in busy, **self._totals([p for p in plan.parts if p.program_id == i])}
                             for i in ids if any(p.program_id == i for p in plan.parts)]}

    @staticmethod
    def _totals(parts: list[data.Part]) -> dict:
        return {what: {"count": sum(p.count for p in parts if p.what == what), "bytes": sum(p.bytes for p in parts if p.what == what)}
                for what in data.WHAT}

    def _take_plan(self, plan_id: str, kind: str) -> Plan:
        plan = self._plans.get(plan_id)
        details = plan is not None and any(part.what == "details" for part in plan.parts)
        reason = self.status()["cannot"]["cleanup"] or (self.cannot_shorten() if details else "")
        if reason:
            raise ApiError(409, reason)
        if (plan is None or plan.kind != kind or time.monotonic() - plan.made >= PLAN_SECONDS
                or not all(data.witness_ok(self.db.q, part) for part in plan.parts)):
            self._plans.pop(plan_id, None)
            raise ApiError(409, PLAN_GONE, code="plan_gone")
        del self._plans[plan_id]
        return plan

    def cleanup(self, plan_id: str, compact: bool) -> None:
        plan = self._take_plan(plan_id, "cleanup")
        self._begin_removal(plan, compact)

    def set_limit(self, plan_id: str) -> None:
        """Switch the limit on, or lower it. Only with a plan, so the user has seen what goes."""
        plan = self._take_plan(plan_id, "limit")
        self.limit.store(True, plan.choice["limit_mb"])
        self.ctx.audit.log("user", "storage.limit", {"on": True, "mb": plan.choice["limit_mb"]})
        if plan.parts:
            self._begin_removal(plan, False)

    def _begin_removal(self, plan: Plan, compact: bool) -> None:
        job = Job(plan.kind, phase="removing", total=sum(part.count for part in plan.parts))
        self._begin(job, lambda job: self._remove(job, plan, compact))

    async def _remove(self, job: Job, plan: Plan, compact: bool) -> dict:
        """In small transactions on the server's own connection, with a pause after each."""
        gone = {what: {"count": 0, "bytes": 0} for what in data.WHAT}
        touched: set[int] = set()
        skipped: dict[int, str] = {}
        outcome, longest = "done", 0.0
        try:
            for part in plan.parts:
                after: int | None = 0
                while after is not None:
                    if self._upgrade():
                        job.stop = job.stop or "upgrade"
                    if job.stop:
                        outcome = "stopped" if job.stop == "user" else job.stop
                        return self._removed(job, plan, compact, outcome, gone, touched, skipped, longest)
                    busy = next((p for p in self._busy() if p["id"] == part.program_id), None)
                    if busy is not None:
                        skipped[part.program_id] = busy["name"]
                        break
                    began = time.monotonic()
                    after = self._batch(job, plan.kind, part, after, gone[part.what], touched)
                    longest = max(longest, time.monotonic() - began)
                    await asyncio.sleep(BATCH_PAUSE)
        except LookupError:
            outcome = "changed"
        return self._removed(job, plan, compact, outcome, gone, touched, skipped, longest)

    def _batch(self, job: Job, why: str, part: data.Part, after: int, gone: dict, touched: set[int]) -> int | None:
        """One transaction. Returns where the next one goes on; None when this part is done."""
        db, size = self.db, 0
        with db.tx():
            if not data.witness_ok(db.q, part):
                raise LookupError("numbers of messages may have been given out again")
            last = data.window(db.q, part.program_id, after, part.upto)
            if last is None:
                return None
            keep = data.protected(db.q, part.program_id)
            for message_id, row_id, saved, old, new in data.candidates(
                    db.q, part.what, part.program_id, after, last, part.top_image, keep, why,
                    secret_guard.card_cleaner(getattr(self.ctx, "guard", None), part.program_id)):
                if row_id not in part.rows:     # a program has worked since the preview, and no longer needs it
                    continue
                if size and size + saved > BATCH_BYTES:
                    return after
                if data.change(db, part.what, row_id, old, new):
                    size += saved
                    gone["count"] += 1
                    gone["bytes"] += saved
                    job.done += 1
                    touched.add(part.program_id)
                after = message_id - 1 if part.what == "attached" else message_id
        return last

    def _removed(self, job: Job, plan: Plan, compact: bool, outcome: str, gone: dict, touched: set[int],
                 skipped: dict[int, str], longest: float) -> dict:
        for program_id in touched:
            self.limit.forget(program_id)
            if self.ctx.runtime is not None:
                self.ctx.runtime.pictures_changed(program_id)
        self.ctx.audit.log("user", "storage.cleanup", {
            "why": plan.kind, "choice": plan.choice, "outcome": outcome, "removed": gone, "programs": sorted(touched),
            "skipped": sorted(skipped), "longest_ms": round(longest * 1000)})
        return {"outcome": outcome, "removed": gone, "freed": sum(item["bytes"] for item in gone.values()),
                "programs": sorted(touched), "skipped": [skipped[i] for i in sorted(skipped)], "compact": compact,
                "seconds": round(time.monotonic() - job.started, 1)}

    def _after_removal(self, result: dict) -> None:
        """What becomes of the space: ``next``, with the reason when it stays for now."""
        space = self.db.space()
        mode = "steps" if space["converted"] else "full"
        automatic = space["converted"] and self.auto
        ended = result.get("outcome") in ("done", "changed")
        if space["free_bytes"] < self.worth[mode]:
            result["next"] = "little"
        elif automatic:
            result["next"] = "automatic"            # now, or as soon as no program works (look_idle)
            if ended and not self.why_not(mode):
                self._begin_compact(mode, automatic=True)
        elif not result.get("compact") or not ended:
            result["next"] = "stays"
        else:
            result["reason"] = self.why_not(mode)
            result["next"] = "not_now" if result["reason"] else mode
            if not result["reason"]:
                self._begin_compact(mode, follows=True)

    # -- settings --------------------------------------------------------------------------------
    def set_auto(self, on: bool) -> None:
        self.db.set_setting("storage_auto_compact", "1" if on else "0")
        self.auto = on
        self._quiet = 0
        job = self.job
        if not on and job is not None and job.automatic and job.mode == "steps":
            self._end(job, "user")
        self.ctx.audit.log("user", "storage.auto", {"on": on})
