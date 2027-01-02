"""One GPU job. The upper half runs in the service, the lower half inside the protected space.

The service writes a job description, ``job.json``, with a closed set of fields, and starts this module in the sandbox
with the job's folder as its only argument. Nothing in the description is a command, an option or an address; the
paths in it are the service's own. The job answers in files of fixed names, and the service believes none of them more
than it has to: numbers are checked, reasons are words of a fixed list, and saves count only when they are complete.

    job.json          the description
    data/             a copy of the dataset: train.jsonl, valid.jsonl, test.jsonl
    saves/<from>/     what the trainer saved in the part of the job that began at step <from>
    progress.jsonl    one line per report
    result.json       how it ended
    out/              the finished files
    log.txt           what the trainer printed

Everything known about MLX-LM is in the section "MLX-LM" and nowhere else. IT HAS NOT YET RUN AGAINST THE REAL PACKAGE:
tests/test_hostgpu_mlx.py has the contract test, which runs as soon as MLX-LM is installed.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from cybertron_common import hostgpu

from . import datasets, models, sandbox, watchdog

FIELDS = {"format": int, "tool": str, "arguments": dict, "model": str, "adapter": str, "converter": str, "base": int,
          "resume": str, "save_every": int, "report_every": int, "memory_gb": (int, float), "has_test": bool,
          "hold": int}
PRACTICE = ("practice-memory", "practice-time")         # jobs of the preflight that have to be stopped
TOOLS = ("gpu_lora_train", "gpu_evaluate", "gpu_fuse", "gpu_quantize", "gpu_convert_gguf", *PRACTICE)
REASONS = {
    "no-mlx": "The training tools are not installed on this Mac, or they do not work.",
    "few-examples": "The dataset has too few examples. It needs at least as many as batch_size.",
    "not-finite": "The training went wrong: the loss is not a number any more. Try a lower learning_rate.",
    "adapter-fit": "This adapter does not fit the model. Use the model it was trained on.",
    "small-model": "This model was made smaller already. Use the full model.",
    "no-converter": "The tool that makes GGUF files is not installed.",
    "not-convertible": "This kind of model cannot be converted to GGUF.",
    "other": "The job did not work.",
}
METRICS = ("train_loss", "test_loss", "perplexity", "peak_memory_gb", "seconds_per_1000_tokens", "examples",
           "billions")
_SAVE = re.compile(r"(\d{1,9})_adapters\.safetensors")
_PROGRESS_BYTES = 8 * 1024 * 1024


# -- outside: description, progress, saves -------------------------------------------------------------

def describe(tool: str, arguments: dict, *, memory_gb: float, model: str = "", adapter: str = "",
             converter: str = "", base: int = 0, resume: str = "", save_every: int = hostgpu.LIMITS["save_every"], report_every: int = 10,
             has_test: bool = False, hold: int = 0) -> dict:
    """``hold``: for the preflight only. The job stands still once the save of this step is there, to be paused."""
    return check_description({
        "format": 1, "tool": tool, "arguments": arguments, "model": model, "adapter": adapter, "converter": converter,
        "base": base, "resume": resume, "save_every": save_every, "report_every": report_every,
        "memory_gb": memory_gb, "has_test": has_test, "hold": hold})


def check_description(data: object) -> dict:
    """Used by both halves. HostGpuError when anything is missing, unknown or out of its bounds."""
    bad = hostgpu.HostGpuError("This is not a job description.")
    if not isinstance(data, dict) or set(data) != set(FIELDS):
        raise bad
    for key, kind in FIELDS.items():
        if not isinstance(data[key], kind) or isinstance(data[key], bool) != (kind is bool):
            raise bad
    if (data["format"] != 1 or data["tool"] not in TOOLS or not 0 <= data["base"] <= 1_000_000
            or not 1 <= data["save_every"] <= 1000 or not 1 <= data["report_every"] <= 1000
            or not 0 < data["memory_gb"] <= 4096 or not 0 <= data["hold"] <= 1000):
        raise bad
    if data["resume"] and not re.fullmatch(r"saves/\d{1,9}/\d{1,9}_adapters\.safetensors", data["resume"]):
        raise bad
    for key in ("model", "adapter", "converter"):
        if data[key] and not os.path.isabs(data[key]):
            raise bad
    if data["tool"] not in PRACTICE:
        if hostgpu.check_arguments(data["tool"], data["arguments"]) != data["arguments"]:
            raise bad               # with every default in it, as it was approved
    elif data["arguments"]:
        raise bad
    return data


def saves(folder: Path) -> list:
    """[(steps of the whole job, path)] of every complete save, newest first. Counted from the files themselves: a note
    about a save could be there without the save."""
    found = []
    try:
        parts = [part for part in os.scandir(folder / "saves") if part.name.isdigit() and len(part.name) < 10
                 and part.is_dir(follow_symlinks=False)]
        for part in parts:
            for entry in os.scandir(part.path):
                match = _SAVE.fullmatch(entry.name)
                if match:
                    found.append((int(part.name) + int(match.group(1)), Path(entry.path)))
    except OSError:
        pass
    return [(step, path) for step, path in sorted(found, reverse=True) if models.complete(path)]


def read_progress(folder: Path, start: int) -> tuple[list, int]:
    """(new reports, where to go on). Only whole lines, only the known keys, only finite numbers."""
    try:
        with datasets.open_plain(folder / "progress.jsonl") as file:
            file.seek(start)
            raw = file.read(_PROGRESS_BYTES)
    except (hostgpu.HostGpuError, OSError):
        return [], start
    end = raw.rfind(b"\n") + 1
    found = []
    for line in raw[:end].splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            out = {key: row[key] for key in ("step", "steps", "minutes_left")
                   if type(row.get(key)) is int and 0 <= row[key] <= 10_000_000}
            out["metrics"] = clean_metrics(row.get("metrics"))
            found.append(out)
    return found, start + end


def clean_metrics(data: object) -> dict:
    out = {}
    for key in METRICS if isinstance(data, dict) else ():
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e12:   # not NaN either
            out[key] = value if isinstance(value, int) else float("%.5g" % value)
    return out


def read_result(folder: Path) -> tuple[bool, str, dict]:
    """(worked, one of REASONS or "", numbers)"""
    data = datasets.read_json(folder / "result.json")
    if not isinstance(data, dict):
        return False, "other", {}
    worked = data.get("ok") is True
    reason = data.get("reason") if isinstance(data.get("reason"), str) and data["reason"] in REASONS else "other"
    return worked, "" if worked else reason, clean_metrics(data.get("metrics"))


def log_end(folder: Path, size: int = 4000) -> str:
    try:
        with datasets.open_plain(folder / "log.txt") as file:
            file.seek(max(0, os.fstat(file.fileno()).st_size - size))
            return file.read(size).decode("utf-8", "replace")
    except (hostgpu.HostGpuError, OSError):
        return ""


def clear(folder: Path, keep_saves: bool) -> None:
    """A job's folder before a part of it starts: nothing is left of the part before but its saves."""
    for entry in list(os.scandir(folder)):
        if keep_saves and entry.name == "saves" and entry.is_dir(follow_symlinks=False):
            continue
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)


class Part:
    """One process of a job, from its start to its end: the whole job, or what runs between two pauses."""

    def __init__(self, own, folder: Path, about: dict, *, seconds: float, reads: tuple = (),
                 on_progress=lambda data: None, every: float = watchdog.EVERY, make=sandbox.command):
        self._own, self._folder, self._about, self._seconds = own, folder, about, seconds
        self._reads, self._on_progress, self._every, self._make = reads, on_progress, every, make
        self._lock = threading.Lock()
        self._process: watchdog.Process | None = None
        self._ended = False
        self._read = 0
        self.peak_gb = 0.0
        self.log = ""                   # the last lines of the trainer, raw

    @property
    def group(self) -> int:
        process = self._process
        return process.group if process and process.code() is None else 0

    def end(self) -> None:
        """Pause or cancel: comes back when the process is gone. Before the start it means: do not start."""
        with self._lock:
            self._ended, process = True, self._process
        if process:
            process.end()

    def run(self) -> tuple[bool, str, dict]:
        """(worked, a plain sentence or "", numbers). After end() it did not work, unless it was done already."""
        datasets.write_json(self._folder / "job.json", self._about)
        line = self._make(self._own, self._folder, "cybertron_hostgpu.runner", str(self._folder), reads=self._reads)
        with self._lock:
            if self._ended:
                return False, "", {}
            self._process = watchdog.Process(line, self._folder, sandbox.environment(self._folder),
                                             self._folder / "log.txt")
        guard = watchdog.Watchdog(self._process.group, self._folder, memory_gb=self._about["memory_gb"],
                                  seconds=self._seconds)
        try:
            reason = watchdog.run(self._process, guard, tick=self._tell, every=self._every)
        finally:
            self._process.end(0)        # also when the guard itself broke: nothing runs unguarded
        self._tell()
        self.log, self.peak_gb = log_end(self._folder), guard.peak_gb
        worked, word, metrics = read_result(self._folder)
        # What the guard measured, not what the job says about itself.
        metrics["peak_memory_gb"] = guard.peak_gb
        if reason:
            return False, reason, metrics
        if self._process.code() == 0 and worked:
            return True, "", metrics
        return False, "" if self._ended else REASONS[word or "other"], metrics

    def _tell(self) -> None:
        reports, self._read = read_progress(self._folder, self._read)
        for report in reports[-1:]:
            self._on_progress(report)


# -- inside ------------------------------------------------------------------------------------------

class JobError(Exception):
    """``args[0]`` is one of REASONS."""


class Job:
    """What the lower half knows: the description, and how to tell the service something."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.about = check_description(datasets.read_json(folder / "job.json"))
        self.arguments = self.about["arguments"]
        self.out = folder / "out"
        self.out.mkdir(mode=0o700, exist_ok=True)
        self._progress = open(folder / "progress.jsonl", "a", encoding="utf-8")

    def tell(self, **report) -> None:
        self._progress.write(json.dumps(report) + "\n")
        self._progress.flush()

    def end(self, **result) -> None:
        datasets.write_json(self.folder / "result.json", result)


def _watch_parent(parent: int) -> None:
    """A job never outlives the service that guards it."""
    while True:
        time.sleep(2)
        if os.getppid() != parent:
            os._exit(3)


def main(folder: Path) -> int:
    os.umask(0o077)
    threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True).start()
    job = Job(folder)
    try:
        metrics = _WORK[job.about["tool"]](job)
    except JobError as error:
        job.end(ok=False, reason=error.args[0])
        return 1
    except BaseException:
        import traceback
        traceback.print_exc()                   # into log.txt; the service shows only its cleaned end
        job.end(ok=False, reason="other")
        return 1
    job.end(ok=True, metrics=metrics)
    return 0


def _rows(path: Path) -> int:
    with open(path, "rb") as file:
        return sum(1 for _ in file)


def _train(job: Job) -> dict:
    mlx, arguments, base = _Mlx(job), job.arguments, job.about["base"]
    left = arguments["iters"] - base
    part = job.folder / "saves" / str(base)
    examples = _rows(job.folder / "data" / "train.jsonl")
    if min(examples, _rows(job.folder / "data" / "valid.jsonl")) < arguments["batch_size"]:
        raise JobError("few-examples")
    last = {}
    if left > 0:
        part.mkdir(mode=0o700, parents=True, exist_ok=True)
        started = time.monotonic()
        first = [None]                  # (time, step) of the first report: loading and compiling is not training

        def trained(step: int, loss: float, memory_gb: float) -> None:
            if not math.isfinite(loss):
                raise JobError("not-finite")
            now = time.monotonic()
            last.update(train_loss=loss, peak_memory_gb=memory_gb)
            begun, done = first[0] or (started, 0)
            if step > done:
                each = (now - begun) / (step - done)
                last["seconds_per_1000_tokens"] = (
                    each * 1000 / (arguments["batch_size"] * arguments["max_seq_length"]))
                minutes = math.ceil((left - step) * each / 60)
            else:
                minutes = 0
            first[0] = first[0] or (now, step)
            job.tell(step=base + step, steps=arguments["iters"], minutes_left=minutes, metrics=last)
            _prune(job.folder)
            if job.about["hold"] and step > job.about["hold"]:      # a step is reported before it is saved
                time.sleep(120)

        def tested(step: int, loss: float) -> None:
            if job.about["has_test"]:
                last["test_loss"] = loss
                job.tell(step=base + step, steps=arguments["iters"], metrics=last)

        mlx.train(part, left, trained, tested)
        _prune(job.folder)
        finished = part / mlx.FINAL_ADAPTER
    else:                               # paused after the last save: nothing is left to train
        finished = job.folder / job.about["resume"]
    if not models.complete(finished):
        raise JobError("other")
    shutil.copyfile(finished, job.out / mlx.FINAL_ADAPTER)
    mlx.write_adapter_settings(job.out)
    job.tell(step=arguments["iters"], steps=arguments["iters"], minutes_left=0, metrics=last)
    return {**last, "examples": examples}


def _prune(folder: Path) -> None:
    """Keep the two newest saves."""
    for _, path in saves(folder)[2:]:
        path.unlink(missing_ok=True)


def _evaluate(job: Job) -> dict:
    examples = _rows(job.folder / "data" / "test.jsonl")
    if examples < job.arguments["batch_size"]:
        raise JobError("few-examples")
    loss, memory = _Mlx(job).evaluate()
    if not math.isfinite(loss):
        raise JobError("not-finite")
    metrics = {"test_loss": loss, "perplexity": math.exp(min(loss, 50)), "peak_memory_gb": memory,
               "examples": examples}
    (job.out / "report.json").write_text(json.dumps(metrics), encoding="utf-8")
    return metrics


def _fuse(job: Job) -> dict:
    memory = _Mlx(job).fuse(job.out)
    _tidy(job.out)
    return {"peak_memory_gb": memory}


def _quantize(job: Job) -> dict:
    if _is_small(Path(job.about["model"])):
        raise JobError("small-model")
    memory = _Mlx(job).quantize(job.out, job.arguments["bits"])
    _tidy(job.out)
    return {"peak_memory_gb": memory}


def _is_small(model: Path) -> bool:
    config = json.loads((model / "config.json").read_text(encoding="utf-8"))
    return bool(config.get("quantization") or config.get("quantization_config"))


def _tidy(folder: Path) -> None:
    """The finished files hold nothing about this Mac: no path, and no card the library writes about the model."""
    for path in folder.iterdir():
        if path.suffix == ".md":
            path.unlink()
        elif path.name in ("config.json", "tokenizer_config.json", "generation_config.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            for key in ("_name_or_path", "name_or_path", "tokenizer_file", "vocab_file"):
                data.pop(key, None)
            path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _convert(job: Job) -> dict:
    """llama.cpp's converter, inside this process: it starts no other program. NOT YET RUN AGAINST THE REAL ONE."""
    folder, model = Path(job.about["converter"]), Path(job.about["model"])
    script = folder / CONVERTER
    if not job.about["converter"] or not script.is_file():
        raise JobError("no-converter")
    memory = 0.0
    if _is_small(model):
        # The converter does not know MLX's packed weights, and most trained models are 4-bit ones. So they are
        # unpacked first, in the job's own folder.
        full = job.folder / "work"
        full.mkdir(mode=0o700)
        memory = _Mlx(job).unpack(full)
        _tidy(full)
        model = full
    import runpy
    sys.path[:0] = [str(folder), str(folder / "packages")]
    sys.argv = [str(script), str(model), "--outfile", str(job.out / "model.gguf"), "--outtype", "f16",
                "--model-name", job.arguments["name"]]
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as error:
        if error.code:
            raise JobError("not-convertible") from None
    except NotImplementedError:
        raise JobError("not-convertible") from None
    return {"peak_memory_gb": memory}


CONVERTER = "convert_hf_to_gguf.py"


def _practice_memory(job: Job) -> dict:
    """Take half as much again as the (lowered) limit and hold it: the guard outside has to end this. On the GPU when
    MLX is there, because that is the memory that matters."""
    step, held = 64 * hostgpu.MB, []
    try:
        import mlx.core as mx

        def take():
            block = mx.ones((step // 4,), dtype=mx.float32)
            mx.eval(block)
            return block
    except ImportError:
        def take():
            return bytearray(os.urandom(4096)) * (step // 4096)
    for _ in range(math.ceil(job.about["memory_gb"] * 1.5 * hostgpu.GB / step)):
        held.append(take())
        time.sleep(0.01)
    time.sleep(60)
    return {}


def _practice_time(job: Job) -> dict:
    time.sleep(60)
    return {}


_WORK = {"gpu_lora_train": _train, "gpu_evaluate": _evaluate, "gpu_fuse": _fuse, "gpu_quantize": _quantize,
         "gpu_convert_gguf": _convert, "practice-memory": _practice_memory, "practice-time": _practice_time}


# -- MLX-LM -----------------------------------------------------------------------------------------
# From here to the end of the class: every name of MLX and MLX-LM that is used, from memory of its source. None of it
# has run against the real package yet. tests/test_hostgpu_mlx.py checks each of them when it is installed.

class _Mlx:
    FINAL_ADAPTER = "adapters.safetensors"      # written by train_model() at the end; its saves are <step>_adapters.safetensors

    def __init__(self, job: Job):
        self.job, self.arguments = job, job.arguments
        try:
            import mlx.core as mx
            import mlx_lm.utils as utils
        except ImportError:
            import traceback
            traceback.print_exc()
            raise JobError("no-mlx") from None
        self.mx, self.utils = mx, utils
        # A guideline only. It makes MLX give memory back earlier; the guard outside is what stops a job.
        mx.set_memory_limit(int(job.about["memory_gb"] * hostgpu.GB))

    def _load(self, adapter: str = "", lazy: bool = False):
        """(model, tokenizer). Our own loading, because the command-line parts of MLX-LM switch trust_remote_code on."""
        try:
            return self.utils.load(self.job.about["model"], tokenizer_config={"trust_remote_code": False},
                                   adapter_path=adapter or None, lazy=lazy)[:2]
        except (KeyError, ValueError):
            if not adapter:
                raise
            import traceback
            traceback.print_exc()
            raise JobError("adapter-fit") from None

    def _peak(self) -> float:
        return self.mx.get_peak_memory() / hostgpu.GB

    def _settings(self) -> dict:
        """rank is ours; scale and dropout are MLX-LM's defaults."""
        return {"fine_tune_type": "lora", "num_layers": self.arguments["num_layers"],
                "lora_parameters": {"rank": self.arguments["rank"], "dropout": 0.0, "scale": 20.0}}

    def write_adapter_settings(self, folder: Path) -> None:
        """MLX-LM's own file also holds every path of this job. Loading an adapter needs only these."""
        (folder / "adapter_config.json").write_text(json.dumps(self._settings(), indent=2), encoding="utf-8")

    def _options(self, **more):
        """Everything train_model() and load_dataset() read, on top of MLX-LM's own defaults."""
        from types import SimpleNamespace

        import mlx_lm.lora as lora
        return SimpleNamespace(**{
            **lora.CONFIG_DEFAULTS, "model": self.job.about["model"], "data": str(self.job.folder / "data"),
            "seed": 0, "batch_size": self.arguments["batch_size"],
            "max_seq_length": self.arguments["max_seq_length"], **more})

    def train(self, part: Path, steps: int, trained, tested) -> None:
        import mlx_lm.lora as lora
        from mlx_lm.tuner.callbacks import TrainingCallback
        from mlx_lm.tuner.datasets import load_dataset

        class Reports(TrainingCallback):
            def on_train_loss_report(self, info: dict) -> None:
                trained(int(info["iteration"]), float(info["train_loss"]), float(info["peak_memory"]))

            def on_val_loss_report(self, info: dict) -> None:
                tested(int(info["iteration"]), float(info["val_loss"]))

        resume = self.job.about["resume"]
        options = self._options(
            **self._settings(), train=True, test=False, iters=steps, learning_rate=self.arguments["learning_rate"],
            lr_schedule=None, optimizer="adam", adapter_path=str(part), save_every=self.job.about["save_every"],
            steps_per_report=self.job.about["report_every"],
            # Without a test dataset the check is a formality on one batch of the training data, and is not reported.
            val_batches=25 if self.job.about["has_test"] else 1,
            steps_per_eval=self.job.about["save_every"] if self.job.about["has_test"] else steps,
            resume_adapter_file=str(self.job.folder / resume) if resume else None, grad_checkpoint=False,
            report_to=None, hf_dataset=None)
        self.mx.random.seed(options.seed)
        model, tokenizer = self._load()
        train_set, valid_set, _ = load_dataset(options, tokenizer)
        lora.train_model(options, model, train_set, valid_set, Reports())

    def evaluate(self) -> tuple:
        from mlx_lm.tuner.datasets import CacheDataset, load_dataset
        from mlx_lm.tuner.trainer import evaluate
        model, tokenizer = self._load(self.job.about["adapter"])
        options = self._options(train=False, test=True, hf_dataset=None)
        _, _, test_set = load_dataset(options, tokenizer)
        loss = evaluate(model=model, dataset=CacheDataset(test_set), batch_size=self.arguments["batch_size"],
                        num_batches=-1, max_seq_length=self.arguments["max_seq_length"])
        return float(loss), self._peak()

    def _config(self) -> dict:
        return json.loads((Path(self.job.about["model"]) / "config.json").read_text(encoding="utf-8"))

    def _save(self, folder: Path, model, tokenizer, config: dict) -> float:
        self.utils.save_model(folder, model)
        self.utils.save_config(config, config_path=folder / "config.json")
        tokenizer.save_pretrained(str(folder))
        return self._peak()

    def fuse(self, folder: Path) -> float:
        from mlx.utils import tree_unflatten
        model, tokenizer = self._load(self.job.about["adapter"])
        merged = [(name, part.fuse()) for name, part in model.named_modules() if hasattr(part, "fuse")]
        if not merged:
            raise JobError("adapter-fit")
        model.update_modules(tree_unflatten(merged))
        return self._save(folder, model, tokenizer, self._config())

    def quantize(self, folder: Path, bits: int) -> float:
        model, tokenizer = self._load(lazy=True)
        model, config = self.utils.quantize_model(model, self._config(), 64, bits)
        return self._save(folder, model, tokenizer, config)

    def unpack(self, folder: Path) -> float:
        model, tokenizer = self._load(lazy=True)
        config = self._config()
        for key in ("quantization", "quantization_config"):
            config.pop(key, None)
        return self._save(folder, self.utils.dequantize_model(model), tokenizer, config)


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
