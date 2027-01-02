"""Looks after the key of the stored secrets while the server runs, and ``/api/secrets`` (SPEC sections 4.3 and 4.7).

The key can arrive after the server has started: the launcher on the user's computer hands it over when everything
is up. Until then ``vault.py`` is locked. From then on this finishes, step by step and each step as often as needed,
what makes the secrets unreadable everywhere else:

    1. encrypt what is stored; go over to the key of the user's keystore when it is there
    2. write the env files of programs anew that are not in memory yet (``gridctl program-env``)
    3. clear the database of leftovers, and encrypt the secrets in the copies that the updater keeps
    4. have root write down which key of the keystore the secrets depend on, and delete its own (``gridctl secrets-adopt``)
    5. take the values of secrets out of the conversations and logs from before (secret_guard.py)

Nothing but the first half of 1 is done while an upgrade works: until it has ended, the copy from before it must stay
what it is, and root's key must stay where it is. 3 to 5 also wait while an upgrade waits for a quiet moment, which is the
same one that they look for, and while storage.py works on the database: both would need it
for themselves. While it copies all of it (``maintenance``) nothing is done at all, because any write would end that.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from . import api_resources, secret_guard, teams, vault
from .api_util import ApiError, get_ctx, json_response, maintenance, read_json
from .gridctl import GridctlError

log = logging.getLogger("cybertron.secrets")

LOOK_SECONDS = 4.0              # while a key is missing, or a better one may come
SETTLED_SECONDS = 60.0
CLEAN_AGAIN_SECONDS = 3600.0    # after the disk was too full to compact the database, or it was too large
BUSY_SECONDS = 3600.0           # so long it waits for a moment in which no program works


def key_folder(fake: bool, data_dir: Path, run_dir: Path) -> vault.KeyFolder:
    return vault.FakeKeys(Path(data_dir) / "fake-keystore") if fake else vault.KeyFolder(run_dir)


class Keeper:
    """``ctx.secrets``."""

    def __init__(self, ctx: Any):
        self.ctx = ctx
        self._task: asyncio.Task | None = None
        self._turn = asyncio.Lock()
        self._copies: dict[str, tuple] = {}     # copies of the database that are done, by their place and state
        self._env_due = True                    # the env files are still to be looked at
        self._told = ""                         # the last failure that was written to the log
        self._clean_at = 0.0                    # not before this moment (time.monotonic)
        self._copies_at = 0.0                   # the same for the copies
        self._busy_since: float | None = None
        self._marks: list[int] | None = None    # secret_guard.work_marks when the secrets were found locked
        self._note_dropped = False              # see _drop_old_note
        self._adopted: str | None = None        # the key of the keystore of which is known that root has written it down

    def start(self) -> None:
        self._look_at_work()
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            if not self.ctx.updates.frozen() and not maintenance(self.ctx):
                self._look_at_work()            # the next start begins to count anew

    async def _run(self) -> None:
        while True:
            try:
                settled = await self.tick()
                if self.ctx.db.vault.state == "ready":
                    await self.scrub()
            except Exception as exc:            # CancelledError is not one
                self._note("looking after the stored secrets failed: %s" % type(exc).__name__)
                settled = False
            await asyncio.sleep(SETTLED_SECONDS if settled else LOOK_SECONDS)

    def _note(self, text: str) -> None:
        """Every few seconds the same line would fill the log."""
        if text != self._told:
            self._told = text
            log.warning("%s", text)

    def working(self) -> bool:
        """It may write at any moment, so storage.py does not begin to copy the database now."""
        return self._turn.locked()

    async def tick(self) -> bool:
        """True when nothing is left to do for now."""
        async with self._turn:
            return await self._tick()

    async def _tick(self) -> bool:
        ctx, box = self.ctx, self.ctx.db.vault
        if maintenance(ctx):
            return False
        frozen = ctx.updates.frozen()
        if box.unlock(may_change_store=not frozen):
            self.changed()
        if not frozen:
            self._look_at_work()
        if frozen or box.state != "ready":
            if not frozen:
                await self._drop_old_note()
            return False
        done = await self._env_files() if self._env_due else True
        if self._held():                        # also when it has begun meanwhile: the database and its copies stay as they are
            return False
        if not box.cleaned() and time.monotonic() >= self._clean_at and self._quiet() and not box.clean():
            self._clean_at = time.monotonic() + CLEAN_AGAIN_SECONDS
        if box.loose_copies and time.monotonic() >= self._copies_at:
            self._copies_at = time.monotonic() + CLEAN_AGAIN_SECONDS
            for path in box.loose_copies:
                self._copies.pop(path, None)
        copies = self._seal_copies()
        if not await self._tell_root(copies):
            return False
        await self._drop_old_note()
        return done and copies and box.store != "local"

    def _held(self) -> bool:
        """An upgrade works or waits, or storage.py works, or a large write-ahead file is still to be copied back."""
        storage = getattr(self.ctx, "storage", None)
        return bool(self.ctx.updates.hold() or maintenance(self.ctx)) or (storage is not None and (storage.job is not None or storage.owed()))

    def _look_at_work(self) -> None:
        """While the secrets are locked nobody can recognise them in a text. Once something has worked meanwhile, what is
        stored is gone through again when they can be read. Noted at once, because the server can be restarted before that."""
        db = self.ctx.db
        locked = db.vault.state == "locked"
        if self._marks is None and not locked:
            return
        marks = secret_guard.work_marks(db)
        if self._marks is not None and marks != self._marks:
            secret_guard.Scrubber(db, self.ctx.guard).again()
        self._marks = marks if locked else None

    async def _drop_old_note(self) -> None:
        """Root has noted a key that was handed over and then never used here. If that key is lost, no other one would be
        taken any more. Once per start of the server is enough."""
        if self._note_dropped or not self.ctx.db.vault.needs_no_host_key():
            return
        try:
            known = await self.ctx.gridctl.run("secrets-status")
            if self.ctx.updates.frozen() or known.get("host"):
                return
            if known.get("pending_id"):
                await self.ctx.gridctl.run("secrets-settle")
            self._note_dropped = True
        except GridctlError as exc:
            self._note("the note about an older key could not be removed: %s" % exc)

    async def _tell_root(self, copies: bool) -> bool:
        """The secrets depend on a key of the keystore: root has to know which one, or a launcher could make another one
        after the next restart. And root's own key goes, when there is one and no copy needs it any more. False when
        this has to be tried again soon."""
        ctx, box = self.ctx, self.ctx.db.vault
        key_id, own = box.host_key(), box.waits_for_root() is not None
        if key_id is None or (key_id == self._adopted and not own):
            return True
        try:
            if not own:
                known = await ctx.gridctl.run("secrets-status")
                if known.get("store") == "host" and known.get("key_id") == key_id:
                    self._adopted = key_id
                    return True
                own = known.get("store") == "local"         # one that could not be opened, so it is not in memory
            if own and not copies:
                return False
            # That the data key is encrypted with this key has to be on the disk before root deletes the other one.
            if self._held() or not ctx.db.checkpoint():
                return False
            await ctx.gridctl.run("secrets-adopt", key_id)
        except GridctlError as exc:
            self._note("the key for the stored secrets could not be recorded yet: %s" % exc)
            return not own
        if maintenance(ctx):                    # root has done it; that is noted here the next time
            return False
        self._adopted = key_id
        box.root_is_done()
        return True

    def _quiet(self) -> bool:
        """A moment in which a large file can be written in one piece: the server does nothing else meanwhile."""
        runtime = getattr(self.ctx, "runtime", None)
        if runtime is None or not runtime.busy_programs():
            self._busy_since = None
            return True
        if self._busy_since is None:
            self._busy_since = time.monotonic()
        return time.monotonic() - self._busy_since >= BUSY_SECONDS

    async def scrub(self) -> bool:
        """Take the values of secrets out of the conversations and logs that are stored already, here and in the copies
        that the updater keeps. True when that is done. Stops as soon as an upgrade or storage.py begins."""
        ctx, held, good = self.ctx, self._held, True
        if not held() and not secret_guard.Scrubber(ctx.db, ctx.guard).done():
            good = await secret_guard.Scrubber(ctx.db, ctx.guard).run(held)
        for path in [Path(path) for path in self._copies]:
            if held():
                return False
            try:
                good = await self._scrub_copy(path) and good
            except (OSError, sqlite3.Error) as exc:
                if os.path.lexists(path):
                    self._note("the conversations in %s could not be checked yet: %s" % (path.name, type(exc).__name__))
                    good = False
                else:
                    self._copies.pop(str(path), None)       # the updater has deleted it, also while this was at work
        return good and not held()

    async def _scrub_copy(self, path: Path) -> bool:
        ctx = self.ctx
        if self._copies.get(str(path)) != self._stamp(path):
            return False
        with contextlib.closing(vault.Copy(path)) as copy:
            work = secret_guard.Scrubber(copy, ctx.guard)
            if work.done():
                return True
            if not self._quiet() or not await work.run(self._held):
                return False
            if not copy.cleaned():
                if not self._quiet():           # a program has begun to work: the copy is found again as one that has changed
                    return False
                ctx.db.vault.compact_copy(copy)
        self._copies[str(path)] = self._stamp(path)
        return True

    def changed(self) -> None:
        """The secrets can be read now, or no longer."""
        ctx, box = self.ctx, self.ctx.db.vault
        self._env_due, self._copies, self._adopted = True, {}, None
        ctx.audit.log("system", "secrets.state", {"state": box.state, "store": box.store})
        log.info("stored secrets: %s%s", box.state, " (key: %s)" % box.store if box.store else "")
        ctx.events.publish("secrets.updated", {"state": box.state})
        teams.refresh(ctx)

    async def _env_files(self) -> bool:
        """Env files live in memory (/run) and are gone after a restart of the machine; an older version kept them on
        the disk; and while the secrets were locked some were written without them."""
        ctx = self.ctx
        programs = ctx.db.q("SELECT id, slug FROM programs ORDER BY id")
        behind = ctx.db.get_setting(vault.BEHIND) is not None
        if not programs:
            self._env_due = False
            return True
        try:
            where = (await ctx.gridctl.run("secrets-status")).get("env") or {}
        except GridctlError as exc:
            self._note("the env files could not be looked at: %s" % exc)
            return False
        done = True
        for program in programs:
            if maintenance(ctx):
                return False
            text = api_resources.program_env_text(ctx, program["id"])
            if not behind and program["id"] not in ctx.env_dirty and (where.get(program["slug"]) == "run" or
                                                                      (not text and where.get(program["slug"]) != "etc")):
                continue
            try:
                await api_resources.sync_program_env(ctx, program)
            except GridctlError as exc:
                self._note("the env file of %s could not be written: %s" % (program["slug"], exc))
                done = False
        if done and behind and ctx.db.vault.state == "ready":
            ctx.db.set_setting(vault.BEHIND, None)
        self._env_due = not done
        return done

    def _seal_copies(self) -> bool:
        folder, good = self.ctx.data_dir / "update", True
        found = [folder / "previous.db"]
        try:
            found += [path for path in (folder / "replaced").glob("grid.db*") if not path.name.endswith(("-wal", "-shm", "-journal"))]
        except OSError:
            return False
        for path in found:
            try:
                before = self._stamp(path)
            except FileNotFoundError:
                continue
            except OSError:
                good = False
                continue
            if self._copies.get(str(path)) == before:
                continue
            if not self._quiet():
                good = False
            elif self.ctx.db.vault.seal_copy(path):
                self._copies[str(path)] = self._stamp(path)
            else:
                self._note("the secrets in %s could not be encrypted yet" % path.name)
                good = False
        there = {str(path) for path in found if os.path.lexists(path)}
        self._copies = {path: stamp for path, stamp in self._copies.items() if path in there}
        self.ctx.db.vault.loose_copies &= there
        return good

    @staticmethod
    def _stamp(path: Path) -> tuple:
        found = os.lstat(path)
        return found.st_ino, found.st_mtime_ns, found.st_size

    async def reset(self) -> list[dict]:
        """Give up what cannot be read. Raises GridctlError, and then nothing has changed."""
        async with self._turn:
            box = self.ctx.db.vault
            box.unlock(may_change_store=False)      # it may have come in this moment
            if box.state == "locked":
                await self.ctx.gridctl.run("secrets-forget")
            gone = box.reset()
            box.unlock(may_change_store=False)
            self.changed()
        self.ctx.audit.log("user", "secrets.reset", {"removed": gone})
        self.ctx.events.publish("providers.updated", {})
        self.ctx.events.publish("resources.updated", {"program_id": None})
        return gone


async def get_secrets(request: web.Request) -> web.Response:
    return json_response(get_ctx(request).db.vault.public())


async def reset_secrets(request: web.Request) -> web.Response:
    """``{"confirm": true}``: remove the stored values that cannot be decrypted, so that they can be entered again."""
    ctx = get_ctx(request)
    data = await read_json(request)
    if data.get("confirm") is not True:
        raise ApiError(400, "confirm must be true: the API keys and passwords that cannot be read are removed for good")
    try:
        await ctx.secrets.reset()
    except GridctlError as exc:
        raise ApiError(exc.status, f"Nothing was removed: {exc}")
    return json_response(ctx.db.vault.public())


async def forget_lost(request: web.Request) -> web.Response:
    """The user has read which ones have to be entered again."""
    ctx = get_ctx(request)
    await read_json(request, allow_empty=True)
    ctx.db.vault.forget_lost()
    return json_response(ctx.db.vault.public())


def setup_routes(app: web.Application) -> None:
    app.router.add_get("/api/secrets", get_secrets)
    app.router.add_post("/api/secrets/reset", reset_secrets)
    app.router.add_post("/api/secrets/seen", forget_lost)
