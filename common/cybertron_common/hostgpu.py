"""The interface ``cybertron.host_gpu`` 1.0: "Use GPU" (SPEC section 14).

Programs train models on the GPU of the computer Cybertron runs on, and never touch the GPU themselves: the control
server asks the owner, and a small service outside the programs' machine does the work. This module is the one
definition of every rule both sides need. The control server and the host service import it; it uses the standard
library only and opens nothing by itself.

    tools        names, arguments, bounds and the strict validator
    digests      what exactly the owner said yes to
    handshake    what the host says about itself, and what may never be in it
    sizing       the estimates a program and the owner both see
    datasets     what one .jsonl file may contain
    requests     the one line the Settings page can leave for the host, and what the host answers
    link         signed messages between the server and the host service
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re

INTERFACE = "cybertron.host_gpu"
VERSION = "1.0"

ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
MODEL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
HEX16, HEX32, HEX64 = (re.compile(r"[0-9a-f]{%d}" % n) for n in (16, 32, 64))

GB = 1024 ** 3
MB = 1024 ** 2

BACKENDS = ("none", "mac-mlx", "windows-cuda-wsl", "windows-rocm", "linux-cuda", "linux-rocm", "container-cuda",
            "container-rocm")
PREVIEW_BACKENDS = ("windows-cuda-wsl",)        # never tried on hardware by us; the page says "Preview"
STATES = ("off", "on", "paused", "halted", "unavailable")
JOB_STATES = ("queued", "running", "paused", "done", "failed", "cancelled")
JOB_ENDED = ("done", "failed", "cancelled")

# The host decides its limits. These are the numbers of this version; nothing that arrives can change one.
LIMITS = {
    "memory_gb": 24, "memory_share": 0.6, "train_hours": 6, "other_hours": 1, "jobs_running": 1, "jobs_queued": 3,
    "workspace_gb": 100, "dataset_mb": 100, "dataset_lines": 200_000, "dataset_line_kb": 64, "fetch_gb": 2,
    "gpu_hours_per_day": 12, "jobs_per_day": 50, "model_downloads_per_day": 5, "installs_per_day": 3,
    "on_requests_per_hour": 10, "requests_per_hour": 30, "save_every": 100,
}
MIN_MEMORY_GB = 16


class HostGpuError(Exception):
    """One plain sentence for the program or the owner. Never a path, never a key."""


# -- tools ---------------------------------------------------------------------------------------

def _id(text: str, required: bool = True) -> dict:
    return {"kind": "id", "text": text, "required": required}


def _int(text: str, low: int, high: int, default: int) -> dict:
    return {"kind": "int", "text": text, "low": low, "high": high, "default": default, "required": False}


def _pick(text: str, values: tuple, default) -> dict:
    return {"kind": "pick", "text": text, "values": values, "default": default, "required": False}


def _path(text: str) -> dict:
    return {"kind": "path", "text": text, "required": True}


_UNIT = _id("The unit this job is for, when a manager starts it within the unit's GPU hours.", required=False)
_MODEL = _id("The id of a model from gpu_workspace_list.")
_BATCH = _int("Examples per step. Fewer need less memory.", 1, 4, 1)
_SEQ = _int("Longest example in tokens. Shorter needs less memory.", 128, 4096, 1024)

TOOLS: dict[str, dict] = {
    "gpu_capabilities": {
        "text": "What this computer's GPU can do for you: which training tools work, the limits, and a guide with "
                "settings that fit. Call this before you plan a training job.",
        "fields": {}},
    "gpu_workspace_list": {
        "text": "The ids of the models you can train, and of your own datasets, jobs and results.",
        "fields": {}},
    "gpu_dataset_upload": {
        "text": "Copy one .jsonl file from your home folder to where training jobs can read it. One JSON object per "
                "line, with \"messages\", \"prompt\" and \"completion\", or \"text\". The user has to approve it.",
        "fields": {"path": _path("The file, relative to your home folder."),
                   "name": _id("A short id for the dataset.")}},
    "gpu_lora_train": {
        "text": "Fine-tune a model with your dataset (LoRA; QLoRA when the model is a 4-bit one). Runs in the "
                "background without network access. The user has to approve it.",
        "fields": {"model": _MODEL, "dataset": _id("The id of the dataset to train with."),
                   "test_dataset": _id("The id of a dataset to check the progress with.", required=False),
                   "name": _id("A short id for the result."),
                   "iters": _int("Training steps.", 1, 5000, 600), "batch_size": _BATCH,
                   "num_layers": _int("How many layers of the model to adapt.", 1, 32, 16),
                   "rank": _pick("Size of the adapter.", (4, 8, 16, 32), 8),
                   "learning_rate": {"kind": "float", "text": "Stays the same for the whole job.", "low": 1e-6,
                                     "high": 1e-3, "default": 1e-5, "required": False},
                   "max_seq_length": _SEQ, "unit": _UNIT}},
    "gpu_evaluate": {
        "text": "Measure how well a model, with or without an adapter, predicts a dataset (loss and perplexity). The "
                "user has to approve it.",
        "fields": {"model": _MODEL, "adapter": _id("The id of an adapter you trained.", required=False),
                   "dataset": _id("The id of the dataset to measure with."), "batch_size": _BATCH,
                   "max_seq_length": _SEQ, "unit": _UNIT}},
    "gpu_fuse": {
        "text": "Merge an adapter into the model it was trained on, so that the result is a model of its own. The user "
                "has to approve it.",
        "fields": {"model": _MODEL, "adapter": _id("The id of the adapter."), "name": _id("A short id for the result."),
                   "unit": _UNIT}},
    "gpu_quantize": {
        "text": "Make a smaller copy of a model. The user has to approve it.",
        "fields": {"model": _MODEL, "bits": _pick("Bits per number.", (4, 8), 4),
                   "name": _id("A short id for the result."), "unit": _UNIT}},
    "gpu_convert_gguf": {
        "text": "Convert a fused model to one GGUF file, which Ollama and other programs can run. The user has to "
                "approve it.",
        "fields": {"model": _MODEL, "name": _id("A short id for the result."), "unit": _UNIT}},
    "gpu_ollama_add": {
        "text": "Add a finished, fused model to Ollama on this computer, so that it can be chosen like any other "
                "model. The user has to approve it.",
        "fields": {"model": _id("The id of the fused or GGUF model."),
                   "name": _id("The name it gets in Ollama."), "unit": _UNIT}},
    "gpu_job_status": {
        "text": "State, progress and numbers of one of your jobs. Jobs take minutes to hours: look again after a "
                "while, not in a loop.",
        "fields": {"job": _id("The id of the job.")}},
    "gpu_job_cancel": {
        "text": "Cancel one of your own jobs.",
        "fields": {"job": _id("The id of the job.")}},
    "gpu_artifact_fetch": {
        "text": "Copy one result file into your home folder. The user has to approve it.",
        "fields": {"artifact": _id("The id of the result."), "file": _id("The name of the file, from gpu_job_status."),
                   "path": _path("Where to put it, relative to your home folder.")}},
}
FREE_TOOLS = ("gpu_capabilities", "gpu_workspace_list", "gpu_job_status", "gpu_job_cancel")
ASKING_TOOLS = tuple(name for name in TOOLS if name not in FREE_TOOLS)      # the owner is asked every single time
QUEUED_TOOLS = tuple(name for name in ASKING_TOOLS if name not in ("gpu_dataset_upload", "gpu_artifact_fetch"))
GRID_ONLY = ("path",)           # where a file is in the program's home is nobody's business on the host


def tool_schema(name: str) -> dict:
    """The JSON schema a model is given for the arguments."""
    properties, required = {}, []
    for key, field in TOOLS[name]["fields"].items():
        kind, entry = field["kind"], {"description": field["text"]}
        if kind in ("id", "path"):
            entry["type"] = "string"
            if kind == "id":
                entry["pattern"] = "^%s$" % ID.pattern
        elif kind == "pick":
            entry.update(type="integer", enum=list(field["values"]))
        else:
            entry.update(type="integer" if kind == "int" else "number", minimum=field["low"], maximum=field["high"])
        if "default" in field:
            entry["default"] = field["default"]
        properties[key] = entry
        if field["required"]:
            required.append(key)
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def check_arguments(tool: str, arguments: object) -> dict:
    """The arguments with their defaults, or HostGpuError. Nothing is corrected or rounded."""
    if tool not in TOOLS:
        raise HostGpuError("There is no such GPU tool.")
    if not isinstance(arguments, dict):
        raise HostGpuError("The arguments have to be an object.")
    fields = TOOLS[tool]["fields"]
    for key in arguments:
        if key not in fields:
            raise HostGpuError("%s does not take \"%s\"." % (tool, str(key)[:40]))
    out = {}
    for key, field in fields.items():
        value = arguments.get(key)
        if value is None:
            if field["required"]:
                raise HostGpuError("\"%s\" is missing." % key)
            if "default" in field:
                out[key] = field["default"]
            continue
        out[key] = _check_value(key, field, value)
    return out


def _check_value(key: str, field: dict, value):
    kind = field["kind"]
    if kind == "id":
        if not isinstance(value, str) or not ID.fullmatch(value):
            raise HostGpuError("\"%s\" has to be an id of small letters, digits, dots and dashes." % key)
        return value
    if kind == "path":
        if (not isinstance(value, str) or not value or len(value) > 500 or value.startswith(("/", "~"))
                or ".." in value.split("/") or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise HostGpuError("\"%s\" has to be a path inside your home folder." % key)
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HostGpuError("\"%s\" has to be a number." % key)
    if kind == "pick":
        if value not in field["values"]:
            raise HostGpuError("\"%s\" has to be one of %s." % (key, ", ".join(map(str, field["values"]))))
        return int(value)
    if kind == "int" and not isinstance(value, int):
        raise HostGpuError("\"%s\" has to be a whole number." % key)
    # A NaN fails both comparisons, so it is refused here too.
    if not field["low"] <= value <= field["high"]:
        raise HostGpuError("\"%s\" has to be between %s and %s." % (key, field["low"], field["high"]))
    return float(value) if kind == "float" else value


# -- digests -------------------------------------------------------------------------------------

def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tool_digests() -> dict[str, str]:
    """A tool whose digest differs between the two sides is not offered and not run."""
    return {name: sha256(canonical({"tool": name, "text": entry["text"], "schema": tool_schema(name)}))
            for name, entry in TOOLS.items()}


def host_arguments(tool: str, arguments: dict, content: dict | None = None) -> dict:
    """What the host gets to see of checked arguments. ``content``: size and sha256 of an upload."""
    out = {key: value for key, value in arguments.items() if key not in GRID_ONLY}
    if tool == "gpu_dataset_upload":
        if not (isinstance(content, dict) and isinstance(content.get("size"), int) and content["size"] >= 0
                and HEX64.fullmatch(str(content.get("sha256")))):
            raise HostGpuError("The size and the fingerprint of the dataset are missing.")
        out.update(size=content["size"], sha256=content["sha256"])
    return out


def params_digest(tool: str, arguments: dict, program: str, created: str, backend: str, device: str) -> str:
    """What the owner said yes to. ``arguments`` are those of host_arguments()."""
    return sha256(canonical({"interface": INTERFACE, "version": VERSION, "tool": tool, "arguments": arguments,
                             "program": program, "created": created, "backend": backend, "device": device}))


# -- handshake -----------------------------------------------------------------------------------

CAPABILITIES = ("lora", "qlora", "evaluate", "fuse", "quantize", "gguf", "ollama_add", "pause_resume", "inference")
_PRIVATE = re.compile(r"/(?:Users|home|private|var|opt|tmp|Library)\b|[A-Za-z]:\\|\b[0-9a-f]{40,}\b")


def handshake(*, state: str, reason: str, backend: str, device: dict, capabilities: dict, tools: list,
              checked: dict | None, packages: dict, session: str) -> dict:
    """Everything the host says about itself, built from a fixed set of fields."""
    data = {
        "interface": INTERFACE, "version": VERSION, "state": state, "reason": "" if state == "on" else reason,
        "backend": backend, "preview": backend in PREVIEW_BACKENDS,
        "device": {"name": str(device.get("name") or "")[:80], "memory_gb": int(device.get("memory_gb") or 0),
                   "gpu_cores": int(device.get("gpu_cores") or 0)},
        "capabilities": {name: bool(capabilities.get(name)) for name in CAPABILITIES}
        | {"checkpoint": "adapter" if capabilities.get("pause_resume") else None},
        "tools": [name for name in TOOLS if name in tools], "tool_digests": tool_digests(),
        "limits": dict(LIMITS, memory_gb=memory_limit_gb(int(device.get("memory_gb") or 0))),
        "checked": {"passed": bool(checked.get("passed")), "at": str(checked.get("at") or "")[:32]} if checked else None,
        "packages": {str(name)[:40]: str(version)[:40] for name, version in packages.items()},
        "session": session,
    }
    return check_handshake(data)


def check_handshake(data: object) -> dict:
    """Used by both sides: by the host before it is sent, by the server when it arrives. Unknown extra fields of a
    newer minor version are dropped."""
    if not isinstance(data, dict) or data.get("interface") != INTERFACE:
        raise HostGpuError("This is not Cybertron's GPU service.")
    version = re.fullmatch(r"(\d{1,3})\.(\d{1,3})", str(data.get("version")))
    if not version or version.group(1) != VERSION.split(".")[0]:
        raise HostGpuError("The GPU part on this computer belongs to another version of Cybertron. Upgrade Cybertron.")
    ok = (data.get("state") in STATES and data.get("backend") in BACKENDS and isinstance(data.get("reason"), str)
          and isinstance(data.get("device"), dict) and isinstance(data.get("limits"), dict)
          and isinstance(data.get("capabilities"), dict) and all(
              isinstance(data["capabilities"].get(name), bool) for name in CAPABILITIES)
          and isinstance(data.get("tools"), list) and all(isinstance(name, str) for name in data["tools"])
          and isinstance(data.get("tool_digests"), dict) and isinstance(data.get("packages"), dict)
          and ID.fullmatch(str(data.get("session"))))
    if not ok or data["capabilities"]["inference"]:
        raise HostGpuError("The GPU part on this computer gave an answer that Cybertron does not understand.")
    if data["state"] != "on" and not data["reason"]:
        raise HostGpuError("The GPU part on this computer did not say why it is not on.")
    known = ("interface", "version", "state", "reason", "backend", "preview", "device", "capabilities", "tools",
             "tool_digests", "limits", "checked", "packages", "session")
    out = {key: data.get(key) for key in known}
    for text in _strings({key: value for key, value in out.items() if key != "tool_digests"}):
        if _PRIVATE.search(text):
            raise HostGpuError("The GPU part on this computer sent something private. It was not used.")
    return out


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def usable_tools(shake: dict) -> list[str]:
    """The tools both sides understand in the same way."""
    own = tool_digests()
    return [name for name in TOOLS if name in shake["tools"] and shake["tool_digests"].get(name) == own[name]]


def clean_text(text: str, limit: int = 2000, user: str = "") -> str:
    """Trainer output and error texts before they leave the host: printable characters, no paths, no user name."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", str(text))
    text = "".join(c if c == "\n" or c.isprintable() else " " for c in text.replace("\r", "\n"))
    text = re.sub(r"[^\s'\":,;()=\[\]]*[/\\][^\s'\":,;()=\[\]]*",
                  lambda found: found.group() if re.fullmatch(r"[\d.]+/[\d.]+", found.group()) else "[path]", text)
    if user:
        text = re.sub(re.escape(user), "[user]", text, flags=re.I)
    return text[-limit:].strip()


# -- sizing --------------------------------------------------------------------------------------

LADDER = (1, 3, 8, 14, 24, 32, 70)      # model sizes the guide talks about, in billions of parameters


def memory_limit_gb(memory_gb: int) -> int:
    return min(LIMITS["memory_gb"], int(memory_gb * LIMITS["memory_share"]))


def estimate(tool: str, *, billions: float, bits: int, gpu_cores: int = 0, measured: dict | None = None,
             batch_size: int = 1, max_seq_length: int = 1024, num_layers: int = 16, iters: int = 0,
             examples: int = 0) -> dict:
    """{"memory_gb", "minutes"}, rounded up. Rough on purpose, and shown as "about". ``measured``: the metrics of a
    finished job with the same model (``peak_memory_gb``, ``seconds_per_1000_tokens``)."""
    weights = billions * bits / 8 * 1.1
    tokens = batch_size * max_seq_length
    if tool == "gpu_lora_train":
        memory = 1.5 + weights + tokens / 1024 * math.sqrt(billions) * (0.5 + num_layers / 16) * 0.8
        work, factor = iters * tokens, 1.0
    elif tool == "gpu_evaluate":
        memory = 1.5 + weights + tokens / 1024 * math.sqrt(billions) * 0.3
        work, factor = max(examples, 1) * max_seq_length, 0.3
    else:                                   # fuse, quantize, convert and add read and write the weights once
        memory = 1.5 + billions * 2 * 1.1
        return {"memory_gb": _up(memory), "minutes": max(1, math.ceil(billions * 0.6))}
    if measured and measured.get("seconds_per_1000_tokens"):
        seconds = work / 1000 * measured["seconds_per_1000_tokens"]
    else:
        seconds = work * billions * factor / (60.0 * max(gpu_cores, 8))
    if measured and measured.get("peak_memory_gb"):
        memory = max(memory * 0.5, float(measured["peak_memory_gb"]))
    return {"memory_gb": _up(memory), "minutes": max(1, math.ceil(seconds / 60))}


def _up(memory: float) -> float:
    return math.ceil(memory * 2) / 2


def largest_model(memory_gb: int) -> int:
    """Billions of parameters a 4-bit model may have on this computer. 0: no training at all."""
    if memory_gb < MIN_MEMORY_GB:
        return 0
    limit = memory_limit_gb(memory_gb)
    return max((size for size in LADDER if estimate("gpu_lora_train", billions=size, bits=4, max_seq_length=512,
                                                    num_layers=8)["memory_gb"] <= limit), default=0)


def guide(device: dict) -> dict:
    """For gpu_capabilities: settings that fit on this computer, from careful to fast."""
    limit, rows = memory_limit_gb(int(device.get("memory_gb") or 0)), []
    for size in LADDER:
        for seq, layers, batch in ((2048, 16, 4), (2048, 16, 2), (1024, 16, 2), (1024, 16, 1), (512, 8, 1)):
            need = estimate("gpu_lora_train", billions=size, bits=4, gpu_cores=int(device.get("gpu_cores") or 0),
                            batch_size=batch, max_seq_length=seq, num_layers=layers, iters=100)
            if need["memory_gb"] <= limit:
                rows.append({"billions": size, "bits": 4, "batch_size": batch, "max_seq_length": seq,
                             "num_layers": layers, "rank": 8, "memory_gb": need["memory_gb"],
                             "minutes_per_100_steps": need["minutes"]})
                break
    return {
        "text": "Start small: 100 to 200 steps with a 4-bit model show whether the data is good. Use at least 50 "
                "examples, and keep some of them apart as a test dataset. If a job needs too much memory, first lower "
                "batch_size, then max_seq_length, then num_layers. Stop when the test loss rises while the training "
                "loss falls. All numbers are estimates.",
        "memory_limit_gb": limit, "sizing": rows}


# -- datasets ------------------------------------------------------------------------------------

ROLES = ("system", "developer", "user", "assistant", "tool")


def check_dataset(file, size: int, look=None) -> dict:
    """{"lines", "form"} of an open .jsonl file (bytes) of ``size`` bytes, or HostGpuError with the number of the line and
    never its content. THE check: the server makes it before the owner is asked, the host again when the file has arrived.
    Line by line, so that the size of the file does not matter. ``look(number, text, row)`` is called for each good line."""
    lines, form, longest = 0, "", LIMITS["dataset_line_kb"] * 1024
    if size > LIMITS["dataset_mb"] * MB:
        raise HostGpuError("The dataset is larger than %d MB." % LIMITS["dataset_mb"])
    while raw := file.readline(longest + 2):
        lines += 1
        if lines > LIMITS["dataset_lines"]:
            raise HostGpuError("The dataset has more than %d lines." % LIMITS["dataset_lines"])
        if len(raw.rstrip(b"\r\n")) > longest:
            raise HostGpuError("Line %d of the dataset is longer than %d KB." % (lines, LIMITS["dataset_line_kb"]))
        if not raw.strip():
            raise HostGpuError("Line %d of the dataset is empty. Every line has to be an example." % lines)
        try:
            text = raw.decode("utf-8")
            row = json.loads(text, parse_constant=_no_constant)
        except (ValueError, RecursionError):
            raise HostGpuError("Line %d of the dataset is not valid JSON." % lines) from None
        found = _form(row, lines)
        if form and found != form:
            raise HostGpuError("Line %d of the dataset has another form than the lines before it." % lines)
        form = found
        if look is not None:
            look(lines, text, row)
    if not lines:
        raise HostGpuError("The dataset is empty.")
    return {"lines": lines, "form": form}


def _form(row: object, line: int) -> str:
    """Which of the three forms one line has."""
    if not isinstance(row, dict):
        raise HostGpuError("Line %d of the dataset is not a JSON object." % line)
    if "messages" in row:
        messages = row["messages"]
        good = isinstance(messages, list) and messages and all(
            isinstance(one, dict) and one.get("role") in ROLES and isinstance(one.get("content"), str)
            for one in messages)
        if not good or not any(one["role"] == "assistant" for one in messages):
            raise HostGpuError("Line %d of the dataset: \"messages\" needs a list with a role and a text for each "
                               "message, and at least one answer of the assistant." % line)
        return "messages"
    if "prompt" in row or "completion" in row:
        if not all(isinstance(row.get(key), str) for key in ("prompt", "completion")) or not row["completion"]:
            raise HostGpuError("Line %d of the dataset needs both \"prompt\" and \"completion\" as text." % line)
        return "completion"
    if isinstance(row.get("text"), str) and row["text"]:
        return "text"
    raise HostGpuError("Line %d of the dataset has none of the known forms: \"messages\", \"prompt\" and "
                       "\"completion\", or \"text\"." % line)


def _no_constant(name: str):
    raise ValueError(name)              # NaN and Infinity are not JSON


# -- requests and offers -------------------------------------------------------------------------

REQUEST_BYTES = 256
OFFER_BYTES = 16 * 1024
# What the Settings page can ask of the host: these forms and nothing else. None names a package, an address, a
# version, a path or a command.
REQUESTS = {
    "on": (HEX32, HEX64),               # nonce, digest of the offer the owner saw
    "off": (),
    "test": (HEX32,),
    "model-add": (HEX32, MODEL_NAME),
    "model-remove": (HEX32, MODEL_NAME),
    "converter-add": (HEX32, HEX64),
    "remove-install": (HEX32,),
    "clear-halt": (HEX32,),
    "host-update": (HEX32, HEX64),      # digest of the signed host files that came with an upgrade
}
PHASES = ("waiting", "downloading", "checking", "installing", "testing", "starting", "removing", "updating", "done",
          "failed", "stopped")
FAILURES = {
    "offline": "The download did not work. Check this computer's internet connection and try again.",
    "mismatch": "A downloaded file was not the expected one, so nothing was installed. Try again later.",
    "disk": "There is not enough free space on this computer.",
    "sandbox": "The safety check of this computer did not pass, so no training can run.",
    "test": "The test job did not work.",
    "memory": "The test job needed more memory than this computer could give.",
    "sudo": "A program with sudo is running. Take sudo away from it and restart its desktop first.",
    "locked": "Use GPU is locked on this computer.",
    "halted": "Use GPU was stopped for safety. Allow it again first.",
    "changed": "What would be installed has changed in the meantime. Look at the list again.",
    "limit": "This was tried too often today. Try again tomorrow.",
    "connection": "Cybertron could not connect the GPU part with the programs.",
    "signature": "The files of this upgrade could not be confirmed, so they were not used.",
    "busy": "This computer is still doing something else for Use GPU. Try again in a minute.",
    "job": "A GPU job is running. Try again when it is done.",
    "first": "Turn on Use GPU first. That installs the tools this needs.",
    "unlisted": "This model is not on the list of this computer any more. Look at the list again.",
    "damaged": "The list of what can be installed is damaged. Upgrade Cybertron, then try again.",
    "early": "Use GPU is not ready for this computer yet. It comes with a later version of Cybertron.",
    "start": "The GPU part of this computer did not start. Restart this computer, then try again.",
    "install": "The downloaded files could not be installed. Try again.",
    "remove": "Not everything could be removed. Restart this computer, then try again.",
    "name": "Another Linux distribution on this computer is called Cybertron-GPU. Rename or remove it first.",
    "other": "Something went wrong.",
}
# The helpers say "other" and then one of these sentences. It is the reason, so it gets its word here.
_REASONS = (
    ("Something else is still being done", "busy"), ("A GPU job is running", "job"), ("Turn Use GPU on first", "first"),
    ("This model is not on the list", "unlisted"), ("The list of this version is damaged", "damaged"),
    ("Use GPU is not in this version yet", "early"), ("There is nothing to install in this version", "early"),
    ("The GPU part did not start", "start"), ("The GPU part did not open", "start"),
    ("The downloaded files could not be installed", "install"), ("Not everything could be removed", "remove"),
    ("The model could not be removed", "remove"), ("There is already another Linux distribution", "name"))


def parse_request(line: object) -> tuple[str, list[str]]:
    """(verb, [id, ...]) of one line, or HostGpuError."""
    if not isinstance(line, str) or len(line) > REQUEST_BYTES or not re.fullmatch(r"[a-z0-9 -]+", line):
        raise HostGpuError("This is not a request.")
    verb, *words = line.split(" ")
    forms = REQUESTS.get(verb)
    if forms is None or len(words) != len(forms) + 1 or not HEX16.fullmatch(words[0]) or not all(
            form.fullmatch(word) for form, word in zip(forms, words[1:])):
        raise HostGpuError("This is not a request.")
    return verb, words


def make_request(verb: str, *words: str) -> str:
    line = " ".join((verb, *words))
    parse_request(line)
    return line


_TEXT = re.compile(r"[A-Za-z0-9 ().,+_-]{0,80}")
_ITEM = {"name": MODEL_NAME, "title": _TEXT, "version": _TEXT, "size_mb": int}
_MODEL_ITEM = {"name": MODEL_NAME, "title": _TEXT, "billions": (int, float), "bits": int, "size_mb": int,
               "license": _TEXT, "installed": bool}
_OFFER = {"format": int, "host_version": _TEXT, "verbs": list, "backend": BACKENDS, "released": bool, "device": dict,
          "install": list, "converter": list, "models": list, "installed": bool, "converter_installed": bool,
          "situation": ("ready", "locked", "halted", "no-gpu", "too-little-memory", "not-yet", "wrong-gpu", "no-driver",
                        "old-system", "port")}


def check_offer(raw: bytes) -> tuple[dict, str]:
    """(offer, digest) of the bytes the host published."""
    if len(raw) > OFFER_BYTES:
        raise HostGpuError("The list of this computer is too long.")
    data = _document(raw, _OFFER)
    _fields(data["device"], {"name": _TEXT, "memory_gb": int, "gpu_cores": int})
    for name in ("install", "converter"):
        for item in data[name]:
            _fields(item, _ITEM)
    for item in data["models"]:
        _fields(item, _MODEL_ITEM)
    if data["format"] != 1 or not all(verb in REQUESTS for verb in data["verbs"] if isinstance(verb, str)):
        raise HostGpuError("The list of this computer is in a form Cybertron does not understand.")
    return data, sha256(raw)


_PROGRESS = {"phase": PHASES, "done": int, "total": int, "failure": str, "detail": str, "request": str}


def check_progress(raw: bytes) -> dict:
    if len(raw) > 4096:
        raise HostGpuError("This is not a progress report.")
    data = _document(raw, _PROGRESS)
    if data["request"] and not HEX16.fullmatch(data["request"]):
        raise HostGpuError("This is not a progress report.")
    data["detail"] = clean_text(data["detail"])
    if data["failure"] and data["failure"] not in FAILURES:
        data["failure"] = "other"       # a word of a newer helper: that it failed still has to be seen
    if data["failure"] == "other":
        data["failure"] = next((word for start, word in _REASONS if data["detail"].startswith(start)), "other")
    return data


def _document(raw: bytes, fields: dict) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise HostGpuError("This computer sent something that Cybertron could not read.") from None
    return _fields(data, fields)


def _fields(data: object, fields: dict) -> dict:
    """Exactly these keys, each with its type, one of its words, or its pattern."""
    good = isinstance(data, dict) and set(data) == set(fields)
    for key, form in fields.items() if good else ():
        value = data[key]
        if isinstance(form, re.Pattern):
            good = good and isinstance(value, str) and bool(form.fullmatch(value))
        elif isinstance(form, tuple) and isinstance(form[0], str):
            good = good and isinstance(value, str) and value in form
        elif form is int or isinstance(form, tuple):
            good = good and isinstance(value, form) and not isinstance(value, bool) and 0 <= value < 2 ** 53
        else:
            good = good and isinstance(value, form)
    if not good:
        raise HostGpuError("This computer sent something that Cybertron could not read.")
    return data


# -- link ----------------------------------------------------------------------------------------

# The closed list of what the server can say to the host service. Nothing here turns the GPU on, clears a halt,
# changes a limit, installs something, or names a path or a command.
LINK_VERBS = {
    "state": (), "workspace": ("program", "created"), "job": ("program", "job"), "jobs": (), "cancel": ("program", "job"),
    "cancel_all": ("program",), "pause": (), "resume": (), "off": (), "audit_tail": (),
    "put_dataset": ("program", "created", "name", "size", "sha256", "offset", "approval", "digest"),
    "submit": ("program", "created", "tool", "arguments", "approval", "digest"),
    "get_artifact": ("program", "created", "artifact", "file", "offset", "approval", "digest"),
}
CHUNK = MB                      # files travel in pieces, so that no side holds one in memory
HEAD_BYTES = 64 * 1024
NONCE_BYTES = 32


def _mac(key: bytes, *parts: bytes) -> str:
    """Every part with its length in front, so that no two lists of parts look the same."""
    return hmac.new(key, b"".join(len(part).to_bytes(8, "big") + part for part in parts), hashlib.sha256).hexdigest()


def hello_mac(key: bytes, side: str, host_nonce: str, server_nonce: str) -> str:
    return _mac(key, b"hello " + side.encode("ascii"), host_nonce.encode("ascii"), server_nonce.encode("ascii"))


def same(one: object, other: str) -> bool:
    return isinstance(one, str) and hmac.compare_digest(one.encode("utf-8", "replace"), other.encode("ascii"))


class Seal:
    """Signs and checks the messages of one connection, after the hello. ``side`` is "server" or "host".

    One message is a head (one line of JSON) and a body of ``size`` bytes. The counter starts at zero with each
    connection, and both random values are part of every signature, so nothing can be played again."""

    def __init__(self, key: bytes, side: str, host_nonce: str, server_nonce: str):
        if len(key) != 32 or side not in ("server", "host"):
            raise ValueError("a key of 32 bytes and a side are needed")
        self._key = key
        self._nonces = (host_nonce.encode("ascii"), server_nonce.encode("ascii"))
        self._own, self._other = (b"ask", b"answer") if side == "server" else (b"answer", b"ask")
        self._sent = self._seen = 0

    def _sign(self, label: bytes, count: int, content: dict, body: bytes) -> str:
        return _mac(self._key, label, *self._nonces, str(count).encode("ascii"), canonical(content),
                    hashlib.sha256(body).digest())

    def seal(self, content: dict, body: bytes = b"") -> bytes:
        if len(body) > CHUNK:
            raise ValueError("the body is too long")
        head = {"n": self._sent, "content": content, "size": len(body),
                "mac": self._sign(self._own, self._sent, content, body)}
        line = canonical(head) + b"\n"
        if len(line) > HEAD_BYTES:
            raise HostGpuError("The message is too long.")
        self._sent += 1
        return line + body

    def open(self, head: dict, body: bytes) -> dict:
        """The content, or HostGpuError. After an error the connection has to end."""
        content = head["content"]
        if head["n"] != self._seen or not same(head["mac"], self._sign(self._other, self._seen, content, body)):
            raise HostGpuError("The connection to the GPU part is not in order.")
        self._seen += 1
        return content


def parse_head(line: bytes) -> dict:
    """The head of a message, checked as far as that is possible without its body."""
    try:
        head = json.loads(line.decode("ascii")) if len(line) <= HEAD_BYTES and line.endswith(b"\n") else None
    except ValueError:
        head = None
    if (not isinstance(head, dict) or set(head) != {"n", "content", "size", "mac"} or type(head["n"]) is not int
            or not isinstance(head["content"], dict) or type(head["size"]) is not int
            or not 0 <= head["size"] <= CHUNK):
        raise HostGpuError("The connection to the GPU part is not in order.")
    return head


def check_verb(content: dict) -> tuple[str, dict]:
    """(verb, fields) of something the server says, with exactly the fields of that verb."""
    verb = content.get("verb")
    fields = {key: value for key, value in content.items() if key != "verb"}
    if not isinstance(verb, str) or verb not in LINK_VERBS or set(fields) != set(LINK_VERBS[verb]):
        raise HostGpuError("The GPU part does not know this message.")
    for key, value in fields.items():
        if key in ("size", "offset"):
            good = type(value) is int and 0 <= value < 2 ** 53
        elif key == "arguments":
            good = isinstance(value, dict)
        elif key in ("digest", "sha256"):
            good = isinstance(value, str) and bool(HEX64.fullmatch(value))
        elif key == "created":
            good = isinstance(value, str) and 0 < len(value) <= 40 and value.isprintable()
        elif key == "program" and verb == "cancel_all":
            good = value == "" or isinstance(value, str) and bool(ID.fullmatch(value))      # "": every program
        else:
            good = isinstance(value, str) and bool(ID.fullmatch(value))
        if not good:
            raise HostGpuError("The GPU part does not understand \"%s\"." % key)
    return verb, fields
