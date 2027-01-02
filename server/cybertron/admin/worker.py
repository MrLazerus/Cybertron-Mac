"""This Cybertron works for another one (SPEC section 13.8).

It connects to the other one over TLS and compares the certificate with the fingerprint from the pairing link before it
sends anything. Nothing here listens, so it works behind a router and inside a virtual machine. A job is a message to one
program the user has chosen for it. That program does it in its sandbox, with its model, its approval mode and the rules
of this computer: the other Cybertron decides what is asked, and never how much is allowed here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket
from typing import Any, AsyncIterator
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp

from .. import __version__, serialize
from ..api_util import ApiError, as_bool, as_str, json_response, read_json
from ..programd_client import ProgramdError
from .ask import program_locked

log = logging.getLogger("cybertron.admin.worker")

RETRY_S = (2, 5, 15, 30, 60)
WAITING_S = 3.0
REQUEST_S = 40.0
TRANSFER_S = 3600.0
MAX_ANSWER = 512 * 1024
MAX_FILE = 200 * 1024 * 1024
MAX_FILES = 20
FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._ -]{0,119}")
NVIDIA = ("nvidia-smi", "/usr/lib/wsl/lib/nvidia-smi")
JOB_TEXT = """This job comes from another Cybertron that the user has connected to this one. The user has approved it there.

%s

%sPut every file that belongs to the result directly into %s/results (no folders in it, at most 20 files). Your last message is sent back as the result: say in it what you did and what came out."""


class Gone(Exception):
    """The other side does not know this machine, or this job, any more."""


class Worker:
    """Part of ``Machines``, whose tables it uses."""

    def __init__(self, machines: Any):
        self.machines = machines
        self.admin, self.ctx, self.db = machines.admin, machines.ctx, machines.db
        self._changed = asyncio.Event()
        self._urgent = asyncio.Event()          # other settings: what is being asked now is out of date
        self._loop_task: asyncio.Task | None = None
        self._job: asyncio.Task | None = None
        self._ends: dict[int, asyncio.Future] = {}
        self._session: aiohttp.ClientSession | None = None
        self._gpu: str | None = None
        self.state, self.problem = "off", ""
        self.retry: tuple = RETRY_S

    # -- settings --------------------------------------------------------------------------------
    def config(self) -> dict:
        kept = serialize.loads(self.db.get_setting("admin_worker"), {})
        return kept if isinstance(kept, dict) else {}

    def _save(self, **new: Any) -> None:
        self.db.set_setting("admin_worker", json.dumps({**self.config(), **new}))
        self._urgent.set()
        self._poke()

    def _poke(self) -> None:
        self._changed.set()
        self.ctx.events.publish("admin.machines", {})

    def secrets(self) -> list[str]:
        token = self.config().get("token")
        return [token, token.partition(".")[2]] if isinstance(token, str) and token else []

    def public(self) -> dict:
        cfg = self.config()
        job = self.db.one("SELECT id, title, status, created_at FROM admin_work WHERE status='running' ORDER BY id DESC LIMIT 1")
        return {"paired": bool(cfg.get("token")), "on": bool(cfg.get("on")), "state": self.state, "problem": self.problem, "address": cfg.get("address") or "",
                "name": cfg.get("name") or "", "number": cfg.get("number") if self.state == "waiting" else None, "program_id": cfg.get("program_id"), "job": job,
                "computer": socket.gethostname()[:60]}

    # -- life ------------------------------------------------------------------------------------
    async def start(self) -> None:
        self.db.x("UPDATE admin_work SET status='failed', error='The machine was restarted during the job.', reported=0, ended_at=? WHERE status='running'",
                  (serialize.now_iso(),))
        self._loop_task = self.admin.spawn(self._loop(), "worker")

    async def close(self) -> None:
        for task in (self._loop_task, self._job):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self._session is not None:
            await self._session.close()

    def program_deleted(self, program_id: int) -> None:
        if self.config().get("program_id") == program_id:
            self._save(program_id=None)

    # -- the connection ----------------------------------------------------------------------------
    def _open(self, cfg: dict, method: str, path: str, **more: Any) -> Any:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        host = "[%s]" % cfg["address"] if ":" in cfg["address"] else cfg["address"]
        headers = {"Authorization": "Bearer " + cfg["token"]} if cfg.get("token") else {}
        more.setdefault("timeout", aiohttp.ClientTimeout(total=REQUEST_S, connect=10))
        return self._session.request(method, "https://%s:%d%s" % (host, cfg["port"], path), headers=headers, allow_redirects=False,
                                     ssl=aiohttp.Fingerprint(bytes.fromhex(cfg["certificate"])), **more)

    async def _call(self, cfg: dict, path: str, body: dict, **more: Any) -> dict:
        async with self._open(cfg, "POST", path, json=body, **more) as answer:
            return await self._answer(answer)

    @staticmethod
    async def _answer(answer: aiohttp.ClientResponse) -> dict:
        raw = b""
        async for chunk in answer.content.iter_chunked(65536):          # read() alone gives what has arrived so far
            raw += chunk
            if len(raw) > MAX_ANSWER:
                raise ApiError(502, "The other Cybertron gave an answer that is too long.")
        data = serialize.loads(raw.decode("utf-8", "replace"), None)
        if answer.status in (200, 201):
            if not isinstance(data, dict):
                raise ApiError(502, "The other Cybertron gave an answer that makes no sense.")
            return data
        data = data if isinstance(data, dict) else {}
        if answer.status in (401, 410):
            raise Gone(str(data.get("code") or ""))
        raise ApiError(answer.status, str(data.get("error") or "The other Cybertron answered with an error.")[:300], code=str(data.get("code") or ""))

    async def _loop(self) -> None:
        failures = 0
        while True:
            self._changed.clear()
            self._urgent.clear()
            cfg = self.config()
            if not cfg.get("token") or not (cfg.get("on") or self._unreported()):
                if cfg.get("token") or self.state != "removed":         # the page says so until it is paired again
                    self._set("off")
                await self._changed.wait()
                continue
            try:
                await self._round(cfg)
                failures = 0
                continue
            except Gone:
                self._set("removed", "The other Cybertron does not know this machine any more. Pair it again.")
                await self._stop_job()
                await self.admin.after_maintenance()
                self._save(token="", on=False)
                continue
            except ApiError as exc:
                if exc.code == "waiting":
                    self._set("waiting")
                    await self._pause(WAITING_S)
                    continue
                self._set("problem", exc.message)
            except aiohttp.ServerFingerprintMismatch:
                self._set("problem", "Another computer answers at this address, or its certificate was replaced. Nothing was sent. Pair it again if you trust it.")
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
                self._set("problem", "The other Cybertron cannot be reached at %s. Is it on, and its connection for other devices?" % cfg.get("address"))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("the worker could not go on")
                self._set("problem", "Something went wrong here. Look at the log of the server.")
            await self._pause(self.retry[min(failures, len(self.retry) - 1)])
            failures += 1

    async def _pause(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._changed.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    def _set(self, state: str, problem: str = "") -> None:
        if (state, problem) != (self.state, self.problem):
            self.state, self.problem = state, problem
            self.ctx.events.publish("admin.machines", {})

    def _unreported(self) -> list[dict]:
        return self.db.q("SELECT * FROM admin_work WHERE reported=0 ORDER BY id")

    def _ready(self, cfg: dict) -> bool:
        runtime, pid = self.ctx.runtime, cfg.get("program_id")
        return bool(cfg.get("on") and pid and self._job is None and not self.admin.may_start() and not runtime.routine_blocked(pid) and runtime.is_free(pid)
                    and not program_locked(self.ctx, pid))

    async def _round(self, cfg: dict) -> None:
        for row in self._unreported():
            if row["status"] != "running":
                try:
                    await self._call(cfg, "/v1/work/%d/report" % row["remote_id"], {"status": row["status"], "result": row["result"] or "", "error": row["error"] or ""})
                except Gone as exc:
                    if str(exc) != "gone":
                        raise
                except ApiError as exc:
                    if exc.code == "waiting" or exc.status not in (400, 404, 409, 413, 422):
                        raise
                    log.warning("the other Cybertron does not take the result of job %s: %s", row["remote_id"], exc.message)     # nor will it later
                await self.admin.after_maintenance()
                self.db.x("UPDATE admin_work SET reported=1 WHERE id=?", (row["id"],))
        if not cfg.get("on") and not self._unreported():
            return
        ready = self._ready(cfg)
        known = [row["remote_id"] for row in self._unreported()]
        ask = asyncio.ensure_future(self._call(cfg, "/v1/work/next", {"ready": ready, "jobs": known, "info": await self._info()}))
        # With "ready" only new settings break off the question, because a job could be on its way. (The other side
        # notices when it never arrived, and sends it again.)
        news = asyncio.ensure_future((self._urgent if ready else self._changed).wait())
        try:
            await asyncio.wait({ask, news}, return_when=asyncio.FIRST_COMPLETED)
            if not ask.done():
                return
            answer = ask.result()
        finally:
            news.cancel()
            if not ask.done():
                ask.cancel()
                await asyncio.gather(ask, return_exceptions=True)
        self._set("connected")
        cancel = answer.get("cancel")
        for number in cancel if isinstance(cancel, list) else []:
            if number in known:
                await self._cancel(number)
        job = answer.get("job")
        if ready and isinstance(job, dict):
            await self.admin.after_maintenance()        # it may have begun after the question was asked
            self._accept(cfg, job)
        elif not ready:
            await self._pause(1.0)

    async def _info(self) -> dict:
        if self._gpu is None:
            self._gpu = await _graphics_card()
        memory = (self.ctx.hostinfo.get() or {}).get("memory") or {}
        return {"gpu": self._gpu, "system": "%s %s" % (os.uname().sysname, os.uname().machine), "version": __version__, "cpus": os.cpu_count() or 0,
                **{"memory_" + key: memory[name] for key, name in (("total", "total"), ("free", "available")) if type(memory.get(name)) is int}}

    # -- a job -------------------------------------------------------------------------------------
    def _accept(self, cfg: dict, job: dict) -> None:
        number, text, files = job.get("id"), job.get("text"), job.get("files")
        if type(number) is not int or not isinstance(text, str) or not text.strip() or len(text) > 30_000 or not isinstance(files, list) or len(files) > MAX_FILES \
                or any(not isinstance(name, str) or not FILE_NAME.fullmatch(name) for name in files):
            log.warning("the other Cybertron sent something that is not a job")
            return
        title = self.admin.redactor.text(" ".join(str(job.get("title") or "A job").split()))[:120]
        row_id = self.db.x("INSERT INTO admin_work(remote_id, title, program_id, status, reported, created_at) VALUES(?,?,?,'running',0,?)",
                           (number, title, cfg["program_id"], serialize.now_iso()))
        self.db.x("DELETE FROM admin_work WHERE reported=1 AND id <= (SELECT id FROM admin_work ORDER BY id DESC LIMIT 1 OFFSET 200)")
        self.admin.log("machine:%s" % cfg.get("address"), "machines.work", {"work": row_id, "title": title, "program_id": cfg["program_id"]})
        self._job = self.admin.spawn(self._do(cfg, row_id, number, title, text, files), "worker-job")
        self.ctx.events.publish("admin.machines", {})

    async def _do(self, cfg: dict, row_id: int, number: int, title: str, text: str, files: list[str]) -> None:
        status, result, error = "failed", "", ""
        pid = cfg["program_id"]
        try:
            program = self.db.one("SELECT * FROM programs WHERE id=?", (pid,))
            if program is None:
                raise ApiError(409, "The program for jobs was deleted.")
            folder = "~/work/%d" % row_id
            await self.ctx.programd.write_file(program["slug"], folder + "/results/.keep", b"")
            for n, name in enumerate(files):
                async with self._open(cfg, "GET", "/v1/work/%d/files/%d" % (number, n), timeout=aiohttp.ClientTimeout(total=TRANSFER_S, sock_read=120)) as answer:
                    if answer.status != 200:
                        await self._answer(answer)
                    await self.ctx.programd.write_file(program["slug"], "%s/%s" % (folder, name), _limited(answer.content.iter_chunked(65536)))
            end = self._ends[row_id] = asyncio.get_running_loop().create_future()
            await self.admin.after_maintenance()        # no work is taken while the database is being copied
            about = "These files belong to the job, in %s: %s\n\n" % (folder, ", ".join(files)) if files else ""
            await self.ctx.runtime.submit(pid, "Job from %s: %s" % (cfg.get("address"), title), source="trigger",
                                          llm_text=JOB_TEXT % (text, about, folder), task={"feature": "machines", "id": row_id})
            run = await end
            if run is None:
                raise ApiError(409, "The job was not started.")
            said = self.db.one("SELECT content FROM messages WHERE run_id=? AND role='assistant' AND kind='text' ORDER BY id DESC LIMIT 1", (run["run_id"],))
            result = (said or {}).get("content") or ""
            if run["outcome"] != "done":
                raise ApiError(409, {"stopped": "The job was stopped on the other machine.", "max_steps": "The program reached its step limit."}.get(
                    run["outcome"], "The program stopped with an error. %s" % (run.get("error") or "")))
            result += await self._send_results(cfg, number, program["slug"], folder + "/results")
            status = "done"
        except Gone:
            error = "The job was cancelled."
        except (ApiError, ProgramdError, RuntimeError, LookupError, ValueError) as exc:
            error = getattr(exc, "message", "") or str(exc)
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            error = "The files of the job could not be transferred."
        except asyncio.CancelledError:
            error = "The job was cancelled."
            if self.admin.closing:
                raise
        finally:
            try:
                await self.admin.after_maintenance()
            finally:                            # the server can stop during that wait: what is done stays done
                self._ends.pop(row_id, None)
                self._job = None
                if not self.admin.closing or (status == "done" and not self.admin.frozen()):
                    self.db.x("UPDATE admin_work SET status=?, result=?, error=?, ended_at=? WHERE id=?",
                              (status, self.admin.redactor.text(result)[:20_000], self.admin.redactor.text(error)[:500], serialize.now_iso(), row_id))
                    self._poke()

    async def _send_results(self, cfg: dict, number: int, slug: str, folder: str) -> str:
        """Returns what has to be added to the result when something stayed here."""
        listing = await self.ctx.programd.list_files(slug, folder)
        names = [e["name"] for e in listing.get("entries", []) if e.get("name") != ".keep"]
        good = [e["name"] for e in listing.get("entries", []) if e.get("type") == "file" and FILE_NAME.fullmatch(e["name"]) and (e.get("size") or 0) <= MAX_FILE][:MAX_FILES]
        for name in good:
            async with self.ctx.programd.open_file(slug, "%s/%s" % (folder, name)) as source:
                async with self._open(cfg, "PUT", "/v1/work/%d/results/%s" % (number, quote(name)), data=_limited(source.chunks()),
                                      timeout=aiohttp.ClientTimeout(total=TRANSFER_S)) as answer:
                    try:
                        await self._answer(answer)
                    except ApiError as exc:
                        if exc.code == "no_program":
                            return "\n\n(%d result files stayed on the other machine, in %s.)" % (len(names), folder)
                        raise
        left = len(names) - len(good)
        return "\n\n(%d results stayed on the other machine: folders, odd names, or too large.)" % left if left else ""

    async def _cancel(self, number: int) -> None:
        row = self.db.one("SELECT * FROM admin_work WHERE remote_id=? AND reported=0 ORDER BY id DESC LIMIT 1", (number,))
        if row is None:
            return
        if row["status"] == "running":
            await self._stop_job()
        await self.admin.after_maintenance()
        self.db.x("UPDATE admin_work SET reported=1 WHERE id=?", (row["id"],))

    async def _stop_job(self) -> None:
        job = self._job
        if job is None:
            return
        row = self.db.one("SELECT id, program_id, run_id FROM admin_work WHERE status='running' ORDER BY id DESC LIMIT 1")
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        if row and hasattr(self.ctx.runtime, "drop_task"):
            self.ctx.runtime.drop_task(row["program_id"], {"feature": "machines", "id": row["id"]})      # it may still wait behind other work
        if row and row["run_id"] and self.ctx.runtime.current_run(row["program_id"]) == row["run_id"]:
            await self.ctx.runtime.stop(row["program_id"])

    def task_started(self, task: dict, run_id: int) -> None:
        self.db.x("UPDATE admin_work SET run_id=? WHERE id=?", (run_id, task.get("id")))

    def task_dropped(self, task: dict) -> None:
        self._finish(task, None)

    def run_ended(self, run: dict) -> None:
        if (run.get("task") or {}).get("feature") == "machines":
            self._finish(run["task"], run)

    def _finish(self, task: dict, run: dict | None) -> None:
        end = self._ends.get(task.get("id"))
        if end is not None and not end.done():
            end.set_result(run)

    # -- the page ------------------------------------------------------------------------------------
    def routes(self, router: Any) -> None:
        router.add_post("/api/admin/machines/worker/pair", self._pair)
        router.add_put("/api/admin/machines/worker", self._settings)
        router.add_delete("/api/admin/machines/worker", self._leave)

    def _program(self, body: dict, default: int | None) -> int | None:
        value = body.get("program_id", default)
        if value is not None and (type(value) is not int or self.db.one("SELECT id FROM programs WHERE id=?", (value,)) is None):
            raise ApiError(400, "Choose the program that does the jobs.")
        return value

    async def _pair(self, request: Any) -> Any:
        body = await read_json(request)
        name = as_str(body, "name", max_len=60, required=True)
        cfg = {**_read_link(as_str(body, "link", max_len=1000, required=True)), "name": name, "program_id": self._program(body, None), "token": ""}
        if cfg["program_id"] is None:
            raise ApiError(400, "Choose the program that does the jobs.")
        if self.config().get("token"):
            raise ApiError(409, "This computer already works for another Cybertron. Disconnect it first.")
        try:
            answer = await self._call(cfg, "/v1/pair", {"kind": "machine", "code": cfg.pop("code"), "name": name})
        except aiohttp.ServerFingerprintMismatch:
            raise ApiError(502, "Another computer answers at this address. Nothing was sent to it.") from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise ApiError(502, "The other Cybertron cannot be reached at %s, port %d. Both computers must be in the same network." % (cfg["address"], cfg["port"])) from None
        except ApiError as exc:
            raise ApiError(409, exc.message) from None
        if not isinstance(answer.get("token"), str) or not re.fullmatch(r"[0-9]{6}", str(answer.get("number"))):
            raise ApiError(502, "The other Cybertron gave an answer that makes no sense.")
        self.db.set_setting("admin_worker", json.dumps({**cfg, "token": answer["token"], "number": answer["number"], "on": True}))
        self.admin.log("user", "machines.worker_paired", {"address": cfg["address"], "program_id": cfg["program_id"]})
        self.state, self.problem = "waiting", ""
        self._poke()
        return json_response({"worker": self.public()}, status=201)

    async def _settings(self, request: Any) -> Any:
        body, cfg = await read_json(request), self.config()
        if not cfg.get("token"):
            raise ApiError(409, "This computer does not work for another Cybertron.")
        new = {"on": as_bool(body, "on", default=bool(cfg.get("on"))), "program_id": self._program(body, cfg.get("program_id"))}
        if new["on"] and new["program_id"] is None:
            raise ApiError(400, "Choose the program that does the jobs.")
        self.admin.log("user", "machines.worker", new)
        self._save(**new)
        if not new["on"]:
            await self._stop_job()
        return json_response({"worker": self.public()})

    async def _leave(self, request: Any) -> Any:
        cfg = self.config()
        await self._stop_job()
        self.db.set_setting("admin_worker", None)
        self._urgent.set()
        self.db.x("UPDATE admin_work SET reported=1 WHERE reported=0")
        self._poke()
        if cfg.get("token"):
            self.admin.log("user", "machines.worker_left", {"address": cfg.get("address")})
            try:
                await self._call(cfg, "/v1/work/leave", {}, timeout=aiohttp.ClientTimeout(total=5))
            except (Gone, ApiError, aiohttp.ClientError, OSError, asyncio.TimeoutError):
                pass                # it shows there as not connected, and can be removed there
        return json_response({"worker": self.public()})


def _read_link(link: str) -> dict:
    parts = urlsplit(link.strip())
    values = {key: found[0] for key, found in parse_qs(parts.query).items()}
    if parts.scheme != "cybertron" or not all(values.get(key) for key in ("address", "port", "code", "certificate", "kind")):
        raise ApiError(400, "This is not a pairing link. Copy all of it from the other Cybertron: Settings > Machines > Add a machine.")
    if values["kind"] != "machine":
        raise ApiError(400, "This link is for a phone. Make one under Settings > Machines on the other Cybertron.")
    from .devices import ADDRESS_RE
    if not ADDRESS_RE.fullmatch(values["address"]) or not re.fullmatch(r"[0-9]{1,5}", values["port"]) or not 0 < int(values["port"]) < 65536 \
            or not re.fullmatch(r"[0-9a-f]{64}", values["certificate"]):
        raise ApiError(400, "This pairing link is damaged. Copy it again.")
    return {"address": values["address"], "port": int(values["port"]), "certificate": values["certificate"], "code": values["code"]}


async def _graphics_card() -> str:
    """Name and memory of an NVIDIA card, "" when there is none or it cannot be asked."""
    tool = next((found for found in map(shutil.which, NVIDIA) if found), None)
    if tool is None:
        return ""
    try:
        proc = await asyncio.create_subprocess_exec(tool, "--query-gpu=name,memory.total", "--format=csv,noheader", stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 10)
    except asyncio.TimeoutError:
        proc.kill()
        return ""
    return out.decode("utf-8", "replace").strip().splitlines()[0][:100] if proc.returncode == 0 and out.strip() else ""


async def _limited(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    total = 0
    async for chunk in chunks:
        total += len(chunk)
        if total > MAX_FILE:
            raise OSError("too large")
        yield chunk
