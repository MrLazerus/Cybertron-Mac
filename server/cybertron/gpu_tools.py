"""The ``gpu_*`` tools of a program (SPEC section 14). Their names and arguments are in cybertron_common/hostgpu.py.

Four of them only look, or end a job of the program itself. Each of the others asks the owner every single time, whatever
the program's approval mode is:

    prepare()   checks everything, builds the card the owner sees, and the digest of what is asked for
    the owner says yes
    execute()   checks everything again, and the digest, and only then does it
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError

from . import serialize, team_tools
from .gpu import Gpu, GpuError, clean_job
from .gpu_units import hours_text
from .programd_client import ProgramdError

CHUNK_SECONDS = 120.0
FREE_GB = 5                     # as in hostgpu/cybertron_hostgpu/service.py
NOT_BY_ITSELF = ("This tool uses the GPU of the user's computer, so only a run that the user started in the chat can ask for it. Tell the "
                 "user what you would like to do and let them start it. Only when other programs gave you the work and the user started all "
                 "of it, the manager of a unit can also ask for a job for that unit, with \"unit\".")
SPECS = [{"type": "function", "function": {"name": name, "description": entry["text"], "parameters": hostgpu.tool_schema(name)}}
         for name, entry in hostgpu.TOOLS.items()]
_TITLES = {
    "gpu_dataset_upload": "Copy a dataset to %s", "gpu_lora_train": "Train a model on the GPU of %s",
    "gpu_evaluate": "Measure a model on the GPU of %s", "gpu_fuse": "Merge a trained adapter into its model on %s",
    "gpu_quantize": "Make a smaller copy of a model on %s", "gpu_convert_gguf": "Convert a model on %s",
    "gpu_ollama_add": "Add a model to Ollama on %s", "gpu_artifact_fetch": "Copy a result from %s to the program",
}


@dataclass
class Ask:
    """What the owner is asked, and what will be done after a yes."""
    tool: str
    args: dict                      # checked, with defaults
    content: dict | None            # size and sha256 of an upload
    digest: str
    session: str
    card: dict
    spool: Path | None = None
    size: int = 0                   # of a file to fetch
    created: str = ""
    extra: dict = field(default_factory=dict)


def size_text(size: int) -> str:
    return "%.1f GB" % (size / hostgpu.GB) if size >= hostgpu.GB else "%.1f MB" % (size / hostgpu.MB) if size >= hostgpu.MB else (
        "%d KB" % max(1, size // 1024))


class GpuTools:
    def __init__(self, gpu: Gpu):
        self.gpu, self.ctx = gpu, gpu.ctx
        self.spool = Path(self.ctx.data_dir) / "gpu-spool"
        self._asks: dict[int, Ask] = {}         # a program does one thing at a time

    # -- which tools ------------------------------------------------------------------------------
    def offered(self, program: dict) -> list[dict]:
        """The tools for one run. With the switch of the program off: none, and the program does not hear of them."""
        if not program.get("host_gpu_tools"):
            return []
        names = {"gpu_capabilities"}
        if self.gpu.linked and self.gpu.shake["state"] in ("on", "paused"):
            names.update(hostgpu.usable_tools(self.gpu.shake))
        return [spec for spec in SPECS if spec["function"]["name"] in names]

    def refused(self, program: dict, tool: str) -> str:
        """Asked again at the call: the switches may have changed during the run."""
        if not program.get("host_gpu_tools"):
            return "The user has switched the GPU tools of this program off."
        if tool == "gpu_capabilities":
            return ""
        try:
            self.gpu.require()
        except GpuError as exc:
            return exc.message
        return "" if tool in hostgpu.usable_tools(self.gpu.shake) else "This computer does not have this tool at the moment."

    # -- before the question ---------------------------------------------------------------------------
    async def prepare(self, program: dict, tool: str, arguments: dict) -> Ask:
        """Everything that would make it fail is said now, and not after the owner was asked."""
        if problem := self.refused(program, tool):
            raise GpuError(problem)
        args = self._arguments(tool, arguments)
        if args.get("unit"):
            self.gpu.units.room(program, args["unit"], 0)
        # The name stays in the record of the computer, where nothing takes a secret out of it again.
        if (name := args.get("name") or "") != self.ctx.guard.of(program["id"]).text(name):
            raise GpuError("The name contains a stored secret. Choose another one.", "invalid", 400)
        self.discard(program["id"])
        works = await self.gpu.workspace(program)
        self.gpu.require()                      # it can have been turned off while the service answered
        ask = Ask(tool, args, None, "", "", {}, created=program["created_at"])
        self._asks[program["id"]] = ask
        facts, warnings, minutes, memory = await self._facts(program, ask, works)
        shake = self.gpu.shake
        if shake is None:
            raise GpuError("Use GPU was turned off.", "gpu_off")
        sent = hostgpu.host_arguments(tool, args, ask.content)
        ask.digest, ask.session = self.gpu.digest(program, tool, sent), shake["session"]
        title = _TITLES[tool] % self.gpu.here()
        if args.get("unit"):
            unit = self.gpu.units.room(program, args["unit"], minutes or 0)
            title += " for the unit %s" % unit["name"]
            facts += [["For the unit", "%s, managed by %s" % (unit["name"], program["name"])],
                      ["GPU hours of the unit", "%s of %s used or planned in 7 days, this job about %s more" % tuple(
                          hours_text(unit[key]) for key in ("taken", "hours", "needs"))],
                      ["The result", "belongs to %s" % program["name"]]]
        ask.card = {"title": title, "facts": facts, "warnings": warnings, "minutes": minutes,
                    "memory_gb": memory, "details": {**sent, "fingerprint": ask.digest}}
        self._audit(program, "gpu.tool_requested", ask)
        return ask

    def _arguments(self, tool: str, arguments: dict) -> dict:
        try:
            args = hostgpu.check_arguments(tool, arguments)
        except HostGpuError as exc:
            raise GpuError(str(exc), "invalid", 400) from None
        return args

    async def _facts(self, program: dict, ask: Ask, works: dict) -> tuple[list, list, int | None, float | None]:
        tool, args = ask.tool, ask.args
        if tool == "gpu_dataset_upload":
            await self._copy(program, ask)
            self._check_disk(ask.content["size"])
            return [["File", args["path"]], ["Name there", args["name"]], ["Size", size_text(ask.content["size"])],
                    ["Examples", str(ask.extra["lines"])]], [], None, None
        results = {result["id"]: result for result in works["results"]}
        if tool == "gpu_artifact_fetch":
            files = {file["name"]: file["bytes"] for file in results.get(args["artifact"], {}).get("files", ())}
            if args["file"] not in files:
                raise GpuError("There is no such result or file. gpu_workspace_list names them.", "gpu_job_unknown")
            ask.size = files[args["file"]]
            if ask.size > hostgpu.LIMITS["fetch_gb"] * hostgpu.GB:
                raise GpuError("The file is too big to copy (at most %d GB)." % hostgpu.LIMITS["fetch_gb"], "gpu_limit")
            return [["Result", args["artifact"]], ["File", args["file"]], ["Size", size_text(ask.size)], ["Goes to", args["path"]]], [], None, None
        return self._job_facts(tool, args, works, results, program["slug"])

    def _limits(self) -> dict:
        return {**hostgpu.LIMITS, **(self.gpu.shake["limits"] if self.gpu.shake else {})}

    def _check_disk(self, more: int = 0) -> None:
        limits, free = self._limits(), (self.gpu.seen.beside or {}).get("free_gb", 0)
        if self.gpu.usage.get("workspace_bytes", 0) + more > limits["workspace_gb"] * hostgpu.GB:
            raise GpuError("The folder for GPU jobs is full (%g GB). The user has to remove results or models first." % limits["workspace_gb"], "gpu_limit")
        if 0 < free < FREE_GB:              # 0: the computer could not say
            raise GpuError(hostgpu.FAILURES["disk"], "gpu_limit")

    def _check_room(self, tool: str, slug: str, name: str) -> None:
        """What the service would refuse because of the other jobs of now and of today."""
        limits, active = self._limits(), [job for job in self.gpu.jobs if job["state"] not in hostgpu.JOB_ENDED]
        if sum(job["state"] == "queued" for job in active) >= limits["jobs_queued"] or len(active) >= limits["jobs_running"] + limits["jobs_queued"]:
            raise GpuError("Too many jobs are waiting already. Try again when one has finished.", "gpu_limit")
        if self.gpu.usage.get("jobs_today", 0) >= limits["jobs_per_day"]:
            raise GpuError("There were %d GPU jobs in the last 24 hours. Try again later." % limits["jobs_per_day"], "gpu_limit")
        if self.gpu.usage.get("gpu_seconds_today", 0) >= limits["gpu_hours_per_day"] * 3600:
            raise GpuError("The GPU worked %g hours in the last 24 hours, which is the limit. Try again later." % limits["gpu_hours_per_day"], "gpu_limit")
        self._check_disk()
        ollama = tool == "gpu_ollama_add"       # names there are for all programs
        if name and any(job["name"] == name and (job["tool"] == "gpu_ollama_add") == ollama and (ollama or job["program"] == slug) for job in active):
            raise GpuError("A job that waits or runs already makes a result called \"%s\". Choose another name." % name, "not_available")

    def _job_facts(self, tool: str, args: dict, works: dict, results: dict, slug: str = "") -> tuple[list, list, int, float]:
        """The service checks all of this again. What it would refuse is refused here, before the owner is asked."""
        limits, name = self._limits(), args.get("name", "")
        self._check_room(tool, slug, name)
        models = {model["id"]: model for model in works["models"]}
        own = results.get(args["model"])
        base = models.get(args["model"]) or (models.get(own.get("model"), {"billions": 0, "bits": 16}) if own else None)
        if base is None or (own is not None and args["model"] not in models and own.get("kind") not in ("model", "gguf")):
            raise GpuError("There is no such model. gpu_workspace_list names those you can use.", "not_available")
        check_model(tool, args["model"], works)
        if tool != "gpu_ollama_add" and name and (name in models or name in results):
            raise GpuError("There is already something called \"%s\". Choose another name." % name, "not_available")
        datasets = {dataset["id"]: dataset for dataset in works["datasets"]}
        for key in ("dataset", "test_dataset"):
            if key in args and args[key] not in datasets:
                raise GpuError("There is no dataset \"%s\". Copy it with gpu_dataset_upload first." % args[key], "not_available")
            examples = datasets[args[key]].get("lines") if key in args else None
            if isinstance(examples, int) and examples < args["batch_size"]:
                raise GpuError("The dataset \"%s\" has too few examples. It needs at least as many as batch_size." % args[key], "not_available")
        if "adapter" in args:
            adapter = results.get(args["adapter"])
            if adapter is None or adapter.get("kind") != "adapter":
                raise GpuError("There is no adapter \"%s\"." % args["adapter"], "not_available")
            if adapter.get("model") != args["model"]:
                raise GpuError("This adapter belongs to another model (%s)." % hostgpu.clean_text(adapter.get("model") or "", 60), "not_available")
        lines = datasets[args["dataset"]].get("lines") if "dataset" in args else 0
        sizes = dict(billions=base["billions"], bits=int(base.get("bits") or 4), examples=lines if isinstance(lines, int) else 0,
                     gpu_cores=self.gpu.shake["device"].get("gpu_cores") or 0,
                     **{key: args[key] for key in ("batch_size", "max_seq_length", "num_layers", "iters") if key in args})
        need, limit = hostgpu.estimate(tool, **sizes, measured=self.gpu.measured(tool, args["model"])), limits.get("memory_gb") or 0
        unmeasured = hostgpu.estimate(tool, **sizes)["memory_gb"]
        if unmeasured > limit and tool != "gpu_ollama_add":     # the service does not look at what was measured
            need["memory_gb"] = max(unmeasured, need["memory_gb"])
        if need["memory_gb"] > limit:
            raise GpuError("This needs about %g GB of memory, and a job may use %g GB here. Lower batch_size first, then max_seq_length, then "
                           "num_layers, or take a smaller model." % (need["memory_gb"], limit), "gpu_limit")
        hours = limits.get("train_hours" if tool == "gpu_lora_train" else "other_hours") or 1
        warnings = []
        if need["minutes"] > hours * 60:
            warnings.append("It may not finish: a job ends after %g hour%s." % (hours, "" if hours == 1 else "s"))
        beside = self.gpu.seen.beside or {}
        memory = self.gpu.shake["device"].get("memory_gb") or 0
        if memory and beside.get("memory_in_use_gb", 0) + need["memory_gb"] > memory:
            warnings.append("Much memory is in use right now. Other apps can become slow while this runs.")
        if tool == "gpu_lora_train" and isinstance(lines, int) and lines < 50:
            warnings.append("The dataset has only %d examples. The result will probably not be good." % lines)
        if tool == "gpu_ollama_add":
            warnings.append("Everybody who uses Ollama on %s can then choose this model." % self.gpu.here())
        names = {"model": "Model", "adapter": "Adapter", "dataset": "Dataset", "test_dataset": "Test dataset", "name": "Name of the result",
                 "iters": "Steps", "bits": "Bits"}
        facts = [[label, str(args[key])] for key, label in names.items() if key in args]
        return facts, warnings, need["minutes"], need["memory_gb"]     # the page shows these two beside the facts

    # -- upload ------------------------------------------------------------------------------------
    async def _copy(self, program: dict, ask: Ask) -> None:
        """Take a copy of the file first. The owner says yes to these bytes; the program can change its own file any time."""
        limit = hostgpu.LIMITS["dataset_mb"] * hostgpu.MB
        name = "%s-%s.jsonl" % (program["slug"], secrets.token_hex(8))
        ask.spool, digest, size = self.spool / name, hashlib.sha256(), 0
        handle = self._open_spool(ask.spool)        # not in a thread: one that is left behind would make the file after the end
        try:
            async with self.ctx.programd.open_file(program["slug"], "~/" + ask.args["path"]) as stream:
                async for piece in stream.chunks():
                    size += len(piece)
                    if size > limit:
                        raise GpuError("The file is too big (at most %d MB)." % hostgpu.LIMITS["dataset_mb"], "gpu_limit")
                    await asyncio.to_thread(_add, handle, digest, piece)
        except ProgramdError as exc:
            raise GpuError("The file could not be read: %s" % exc, "not_available") from None
        finally:
            await asyncio.to_thread(handle.close)
        known = team_tools.secrets_of(self.ctx.db, program["id"])
        if known.unreadable:        # the program can still have a value from before, and nobody could tell
            raise GpuError("Stored secrets that you can use are locked, so the file cannot be checked for them. The user can see in "
                           "Settings > Stored secrets what to do.", "not_available")
        ask.extra["lines"] = await asyncio.to_thread(check_dataset, ask.spool, size, known)
        ask.content = {"size": size, "sha256": digest.hexdigest()}

    def _open_spool(self, path: Path) -> Any:
        self.spool.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.spool, 0o700)
        return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "wb")

    def discard(self, program_id: int) -> None:
        """After a yes that was carried out, a no, an error, or nothing: the copy goes."""
        ask = self._asks.pop(program_id, None)
        if ask is not None and ask.spool is not None:
            with contextlib.suppress(OSError):
                ask.spool.unlink(missing_ok=True)

    def clear_spool(self) -> None:
        shutil.rmtree(self.spool, ignore_errors=True)

    # -- after the yes -------------------------------------------------------------------------------------
    async def execute(self, program: dict, tool: str, arguments: dict, approval_id: int | None = None) -> dict:
        """{"ok", "text"}; never raises for something that only did not work."""
        try:
            if problem := self.refused(program, tool):
                return {"ok": False, "text": problem}
            args = self._arguments(tool, arguments)
            if tool in hostgpu.FREE_TOOLS:
                return {"ok": True, "text": await getattr(self, "_" + tool[4:])(program, args)}
            ask = self._confirmed(program, tool, args)
            # An id of its own beside the number: numbers can come again after a chat was cleared, and the service takes
            # every approval once.
            approval = "a%d-%s" % (approval_id or 0, secrets.token_hex(8))
            if tool == "gpu_dataset_upload":
                return {"ok": True, "text": await self._upload(program, ask, approval)}
            if tool == "gpu_artifact_fetch":
                return {"ok": True, "text": await self._fetch(program, ask, approval)}
            job = await self.gpu.submit(program, tool, hostgpu.host_arguments(tool, args), approval, ask.digest, minutes=ask.card["minutes"],
                                        started=lambda job: self._audit(program, "gpu.job_started", ask, job=job["id"]))
            return {"ok": True, "text": "The job %s was accepted%s. It takes about %d minutes. Look at it with gpu_job_status after a while, not in "
                                        "a loop." % (job["id"], " as number %d in the queue" % job["place"] if job.get("place") else "", ask.card["minutes"])}
        except GpuError as exc:
            return {"ok": False, "text": exc.message}

    def _confirmed(self, program: dict, tool: str, args: dict) -> Ask:
        """Is this still exactly what the owner said yes to, and may it still be done?"""
        ask = self._asks.get(program["id"])
        if (ask is None or ask.tool != tool or not ask.digest or program["created_at"] != ask.created
                or self.gpu.shake["session"] != ask.session
                or self.gpu.digest(program, tool, hostgpu.host_arguments(tool, args, ask.content)) != ask.digest):
            raise GpuError("Something has changed since the user was asked, so nothing was done. Ask again.", "gpu_offer_changed")
        return ask

    async def _upload(self, program: dict, ask: Ask, approval: str) -> str:
        size, offset, answer = ask.content["size"], 0, {}
        handle = open(ask.spool, "rb")
        try:
            while offset < size:
                piece = await asyncio.to_thread(handle.read, hostgpu.CHUNK)
                answer, _ = await self.gpu.ask("put_dataset", piece, timeout=CHUNK_SECONDS, check=self.gpu.require, program=program["slug"], created=program["created_at"],
                                               name=ask.args["name"], size=size, sha256=ask.content["sha256"], offset=offset,
                                               approval=approval, digest=ask.digest)
                offset += len(piece)
                if offset < size and answer.get("next") != offset:
                    raise GpuError("The dataset could not be copied. Try again.")
        finally:
            await asyncio.to_thread(handle.close)
        if not isinstance(answer.get("dataset"), dict):
            raise GpuError("The dataset could not be copied. Try again.")
        self._audit(program, "gpu.dataset_uploaded", ask)
        return "The dataset \"%s\" is ready: %d examples, %s." % (ask.args["name"], ask.extra["lines"], size_text(size))

    async def _fetch(self, program: dict, ask: Ask, approval: str) -> str:
        problem: list[GpuError] = []
        pieces = self._pieces(program, ask, approval, problem)
        try:
            await self.ctx.programd.write_file(program["slug"], "/home/program-%s/%s" % (program["slug"], ask.args["path"]), pieces)
        except ProgramdError as exc:        # also when the pieces ended: then that is the reason
            raise problem[0] if problem else GpuError("The file could not be written: %s" % exc, "not_available") from None
        finally:
            with contextlib.suppress(RuntimeError):     # whoever sends them has not noticed the end yet, and closes them itself
                await pieces.aclose()
        self._audit(program, "gpu.result_fetched", ask)
        return "%s was copied to ~/%s (%s)." % (ask.args["file"], ask.args["path"], size_text(ask.size))

    async def _pieces(self, program: dict, ask: Ask, approval: str, problem: list[GpuError]) -> AsyncIterator[bytes]:
        """``problem`` gets the reason when they end too early: on the way through the connection to the program it is lost."""
        try:
            async for piece in self._checked_pieces(program, ask, approval):
                yield piece
        except GpuError as exc:
            problem.append(exc)
            raise

    async def _checked_pieces(self, program: dict, ask: Ask, approval: str) -> AsyncIterator[bytes]:
        """The last piece is given only when the whole file is what the service said, so that a broken one never
        takes its place."""
        digest, offset, held = hashlib.sha256(), 0, b""
        while True:
            answer, piece = await self.gpu.ask("get_artifact", timeout=CHUNK_SECONDS, check=self.gpu.require, program=program["slug"], created=program["created_at"],
                                               artifact=ask.args["artifact"], file=ask.args["file"], offset=offset, approval=approval, digest=ask.digest)
            await asyncio.to_thread(digest.update, piece)
            offset += len(piece)
            if answer.get("size") != ask.size or offset > ask.size or (not piece and offset < ask.size):
                raise GpuError("The file has changed on the way. Try again.")
            if offset == ask.size:
                if answer.get("sha256") != digest.hexdigest():
                    raise GpuError("The file did not arrive in one piece. Try again.")
                yield held + piece
                return
            if held:
                yield held
            held = piece

    # -- tools that do not ask --------------------------------------------------------------------------------
    async def _capabilities(self, program: dict, args: dict) -> str:
        gpu, (state, reason, _) = self.gpu, self.gpu.state()
        if not gpu.linked:
            return _json({"state": state, "reason": reason or "Use GPU is %s. The user can turn it on in Settings." % (
                "off" if state == "off" else "not ready yet")})
        shake, units = gpu.shake, gpu.units.managed(program)
        return _json({
            **({"units_you_manage": units} if units else {}),
            "state": state, "reason": reason, "device": shake["device"], "can": [name for name, good in shake["capabilities"].items() if good is True],
            "tools": hostgpu.usable_tools(shake), "limits": shake["limits"], "used_today": gpu.usage, "guide": hostgpu.guide(shake["device"]),
            "approval": "The user is asked for every job, upload and copy of a result, also when you work without approvals otherwise."})

    async def _workspace_list(self, program: dict, args: dict) -> str:
        works = await self.gpu.workspace(program)
        return _json({**works, "jobs": [_short(job) for job in self.gpu.jobs if self.gpu.owns(program, job["id"])]})

    async def _job_status(self, program: dict, args: dict) -> str:
        if not self.gpu.owns(program, args["job"]):
            raise GpuError("You have no such job.", "gpu_job_unknown")
        answer, _ = await self.gpu.ask("job", program=program["slug"], job=args["job"])
        job = clean_job(answer.get("job"))
        if job is None:
            raise GpuError("The GPU part of this computer gave an answer that Cybertron does not understand.")
        works = await self.gpu.workspace(program) if job["state"] == "done" else {"results": []}
        return _json({**_short(job), "results": [result for result in works["results"] if result["id"] in (job["name"], job["id"])]})

    async def _job_cancel(self, program: dict, args: dict) -> str:
        if not self.gpu.owns(program, args["job"]):
            raise GpuError("You have no such job.", "gpu_job_unknown")
        job = await self.gpu.cancel_job(program["slug"], args["job"])
        self.ctx.audit.log("program:" + program["slug"], "gpu.job_cancelled", {"job": args["job"]})
        return "The job %s is %s." % (args["job"], job["state"])

    def denied(self, program: dict, status: str) -> None:
        ask = self._asks.get(program["id"])
        if ask is not None:
            self._audit(program, "gpu.job_denied", ask, answer=status)

    def _audit(self, program: dict, action: str, ask: Ask, **more: Any) -> None:
        """Ids and the fingerprint. Never a path, a content or an example."""
        ids = {key: ask.args[key] for key in ("model", "dataset", "adapter", "artifact", "name", "unit") if key in ask.args}
        self.ctx.audit.log("program:" + program["slug"], action, {"tool": ask.tool, **ids, "digest": ask.digest, **more})


def _add(handle: Any, digest: Any, piece: bytes) -> None:
    handle.write(piece)
    digest.update(piece)


def _short(job: dict) -> dict:
    return {key: value for key, value in job.items() if key not in ("program", "approval", "digest") and value not in ("", None, {})}


def _json(value: Any) -> str:
    return serialize.dumps(value)


def check_model(tool: str, name: str, works: dict) -> None:
    """Can this tool work with this model at all? ``works``: what gpu.workspace() gave. The same rules as in the backends."""
    own = next((result for result in works["results"] if result["id"] == name), None)
    about = next((model for model in works["models"] if model["id"] == name), {})
    gguf, bits = own is not None and own.get("kind") == "gguf", about.get("bits") or 16
    if gguf and tool != "gpu_ollama_add":
        raise GpuError("A GGUF file can only be added to Ollama or copied. Take the model it was made from.", "not_available")
    if tool in ("gpu_ollama_add", "gpu_convert_gguf") and not gguf and (own is None or about.get("fused") is False):
        raise GpuError("This works only with a finished model of your own. Merge your adapter with gpu_fuse first.", "not_available")
    if tool == "gpu_ollama_add" and not gguf and bits < 16:
        raise GpuError("Ollama cannot read this model as it is. Convert it with gpu_convert_gguf first.", "not_available")
    if tool == "gpu_quantize" and bits < 16:
        raise GpuError("This model was made smaller already. Use the full model.", "not_available")


def check_dataset(path: Path, size: int, known: dict) -> int:
    """How many examples. ``known``: the secrets this program can use; they would end up in the model."""
    def look(number: int, text: str, row: dict) -> None:
        # As it is written, and as it reads: a letter can be written as an escape sequence.
        name = team_tools.secret_in(text, known) or team_tools.secret_in(json.dumps(row, ensure_ascii=False), known)
        if name:
            raise GpuError("Line %d contains the secret %s. Take it out first: a model would learn it." % (number, name), "invalid")

    try:
        with open(path, "rb") as handle:
            return hostgpu.check_dataset(handle, size, look if known else None)["lines"]
    except HostGpuError as exc:
        raise GpuError(str(exc), "invalid") from None
