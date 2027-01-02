"""One GPU job on an NVIDIA card: PyTorch, Transformers, PEFT and bitsandbytes in place of MLX-LM.

The job description, the files of a job, what is believed of them, and the steps of each tool are those of runner.py.
This file brings the engine they work with (``_Torch``, with the same few methods as ``runner._Mlx``) and a guard that
also sees the memory of the card.

A model that is stored with 4 or 8 bits is trained as it is (QLoRA), any other one in 16 bits (LoRA). Training is a
short loop of our own: the trainer that comes with Transformers saves its state as pickle, and can call other services.
A save holds the trained weights and nothing else, so after a pause the optimizer starts anew, as on a Mac.

NOT YET RUN AGAINST THE REAL PACKAGES OR ON A CARD. tests/test_hostgpu_cuda.py uses stand-ins with the names used here,
which proves only our own half.
"""
from __future__ import annotations

import contextlib
import json
import math
import random
import re
import sys
from pathlib import Path

from cybertron_common import hostgpu

from . import datasets, detect, runner, sandbox, sandbox_linux, watchdog
from .runner import JobError

MODULE = "cybertron_hostgpu.runner_cuda"
REASONS = {**runner.REASONS,
           "no-mlx": "The training tools are not installed on this computer, or they do not work.",
           "card-memory": "The graphics card does not have enough free memory for this job. Lower batch_size or "
                          "max_seq_length, use a smaller model, or close programs that use the card."}
BLIND = "Stopped: the memory of the graphics card could not be measured."
# The parts of a layer that are trained, by their usual names. A model gets those of them it has.
TARGETS = ("q_proj", "k_proj", "v_proj", "o_proj", "qkv_proj", "query_key_value", "c_attn")


# -- outside -----------------------------------------------------------------------------------------------

def footprint(pid: int) -> tuple[int, int] | None:
    """Like watchdog.footprint(), without the pages of files: a model that is being read is not memory in use."""
    try:
        text = Path("/proc/%d/status" % pid).read_text()
        rows = dict(row.split(":", 1) for row in text.splitlines() if ":" in row)
        now = sum(int(rows[name].split()[0]) * 1024 for name in ("RssAnon", "RssShmem"))
        return now, now
    except (OSError, KeyError, ValueError):
        return None


def card_used_mb(card: int) -> int:
    """-1 when it cannot be read."""
    return next((one.used_mb for one in detect.nvidia_cards() if one.index == card), -1)


class Guard(watchdog.Watchdog):
    """Also the card. Inside WSL nvidia-smi does not say which program uses how much, so what was in use before the job
    is taken off. Another program that takes memory in the meantime counts against the job: too strict, never too lax."""

    def __init__(self, *arguments, used=lambda: 0, before: int = 0, **more):
        more.setdefault("footprint", footprint if sys.platform == "linux" else watchdog.footprint)
        super().__init__(*arguments, **more)
        self._used, self._before, self._unseen = used, before, 0

    def look(self) -> str:
        reason = super().look()
        used = self._used()
        if used < 0:
            self._unseen += 1
            return reason or (BLIND if self._unseen >= 3 else "")
        self._unseen = 0
        mine = max(0, used - self._before) * hostgpu.MB
        self.peak = max(self.peak, mine)
        return reason or (watchdog.MEMORY % self.memory_gb if mine > self.memory_gb * hostgpu.GB else "")


class Part(runner.Part):
    """One process of a job. As runner.Part, with the module, the guard and the reasons of this file."""

    def __init__(self, *arguments, used=lambda: 0, make=sandbox_linux.command, **more):
        super().__init__(*arguments, make=make, **more)
        self._used = used

    def run(self) -> tuple[bool, str, dict]:
        datasets.write_json(self._folder / "job.json", self._about)
        line = self._make(self._own, self._folder, MODULE, str(self._folder), reads=self._reads)
        before = self._used()
        if before < 0:
            return False, BLIND, {}
        with self._lock:
            if self._ended:
                return False, "", {}
            self._process = watchdog.Process(line, self._folder, sandbox.environment(self._folder),
                                             self._folder / "log.txt")
        guard = Guard(self._process.group, self._folder, memory_gb=self._about["memory_gb"], seconds=self._seconds,
                      used=self._used, before=before)
        try:
            reason = watchdog.run(self._process, guard, tick=self._tell, every=self._every)
        finally:
            self._process.end(0)        # also when the guard itself broke: nothing runs unguarded
        self._tell()
        self.log, self.peak_gb = runner.log_end(self._folder), guard.peak_gb
        worked, word, metrics = runner.read_result(self._folder)
        metrics["peak_memory_gb"] = guard.peak_gb
        if reason:
            return False, reason, metrics
        if self._process.code() == 0 and worked:
            return True, "", metrics
        return False, "" if self._ended else REASONS[self._word(word)], metrics

    def _word(self, word: str) -> str:
        """runner.read_result() does not know the one reason that only exists here."""
        data = datasets.read_json(self._folder / "result.json")
        if isinstance(data, dict) and data.get("reason") == "card-memory":
            return "card-memory"
        return word or "other"


# -- inside ------------------------------------------------------------------------------------------------

def rows_of(path: Path, tokenizer, longest: int) -> list:
    """The examples as lists of numbers: the three forms datasets.py lets through. Without a chat template of its own
    a model gets the messages as plain text."""
    found = []
    with open(path, encoding="utf-8") as file:
        for line in file:
            row, more = json.loads(line), {}
            if "messages" in row or "prompt" in row:
                messages = row.get("messages") or [{"role": "user", "content": row["prompt"]},
                                                   {"role": "assistant", "content": row["completion"]}]
                if getattr(tokenizer, "chat_template", None):
                    text = tokenizer.apply_chat_template(messages, tokenize=False)
                    more = {"add_special_tokens": False}        # the template has put them in
                else:
                    text = "\n".join("%s: %s" % (one["role"], one["content"]) for one in messages)
            else:
                text = row["text"]
            numbers = list(tokenizer(text, truncation=True, max_length=longest, **more)["input_ids"])
            end = tokenizer.eos_token_id
            if end is not None and len(numbers) < longest and numbers[-1:] != [end]:
                numbers.append(end)
            if len(numbers) > 1:
                found.append(numbers)
    return found


def order(count: int, size: int, steps: int, start: int, seed: int = 0):
    """The examples of each step, as numbers of rows. The same for the same seed, so that a job that goes on after a
    pause continues with the examples it has not seen, not with the first ones again."""
    step, turn = 0, 0
    while step < start + steps:
        mixed = list(range(count))
        random.Random("%d/%d" % (seed, turn)).shuffle(mixed)
        turn += 1
        for at in range(0, count - size + 1, size):
            step += 1
            if step > start:
                yield mixed[at:at + size]
            if step == start + steps:
                return


class _Torch:
    """What runner.py asks of an engine, with the names of PyTorch, Transformers, PEFT and safetensors."""
    FINAL_ADAPTER = "adapters.safetensors"          # in a job's own folder; a finished adapter has PEFT's name

    def __init__(self, job: runner.Job):
        self.job, self.arguments = job, job.arguments
        try:
            import peft
            import torch
            import transformers
        except ImportError:
            import traceback
            traceback.print_exc()
            raise JobError("no-mlx") from None
        self.torch, self.transformers, self.peft = torch, transformers, peft
        if not torch.cuda.is_available():
            print("PyTorch does not see the card", file=sys.stderr)
            raise JobError("no-mlx")
        # PyTorch refuses to take more. The guard outside is what stops a job that finds another way.
        total = torch.cuda.get_device_properties(0).total_memory
        torch.cuda.set_per_process_memory_fraction(min(1.0, job.about["memory_gb"] * hostgpu.GB / total), 0)

    @contextlib.contextmanager
    def _fits(self):
        try:
            yield
        except self.torch.cuda.OutOfMemoryError:
            import traceback
            traceback.print_exc()
            raise JobError("card-memory") from None

    def _peak(self) -> float:
        return self.torch.cuda.max_memory_allocated() / hostgpu.GB

    def _config(self) -> dict:
        return json.loads((Path(self.job.about["model"]) / "config.json").read_text(encoding="utf-8"))

    def _small(self, bits: int):
        half = self.torch.bfloat16
        if bits == 8:
            return self.transformers.BitsAndBytesConfig(load_in_8bit=True)
        return self.transformers.BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                    bnb_4bit_compute_dtype=half, bnb_4bit_use_double_quant=True)

    def _load(self, adapter: str = "", bits: int = 0):
        """(model, tokenizer). Never the network, never code or pickle of a model."""
        folder, more = self.job.about["model"], {}
        if bits:
            more["quantization_config"] = self._small(bits)
        closed = {"trust_remote_code": False, "local_files_only": True}
        tokenizer = self.transformers.AutoTokenizer.from_pretrained(folder, **closed)
        model = self.transformers.AutoModelForCausalLM.from_pretrained(
            folder, use_safetensors=True, torch_dtype=self.torch.bfloat16, device_map={"": 0}, **closed, **more)
        if adapter:
            try:
                model = self.peft.PeftModel.from_pretrained(model, adapter, is_trainable=False, local_files_only=True)
            except (KeyError, ValueError, RuntimeError) as error:
                if isinstance(error, self.torch.cuda.OutOfMemoryError):
                    raise
                import traceback
                traceback.print_exc()
                raise JobError("adapter-fit") from None
        return model, tokenizer

    # -- training --------------------------------------------------------------------------------------------

    def _adapter(self, model):
        """The settings of a new adapter: the last ``num_layers`` layers, as on a Mac."""
        names = [name for name, _ in model.named_modules()]
        layers = [int(found.group(1)) for name in names if (found := re.search(r"\.(?:layers|h)\.(\d+)\.", name))]
        targets = sorted({name.rsplit(".", 1)[-1] for name in names} & set(TARGETS))
        if not layers or not targets:
            print("this kind of model has no layers with a known name", file=sys.stderr)
            raise JobError("other")
        total, rank = max(layers) + 1, self.arguments["rank"]
        return self.peft.LoraConfig(
            r=rank, lora_alpha=2 * rank, lora_dropout=0.0, bias="none", task_type="CAUSAL_LM", target_modules=targets,
            layers_to_transform=list(range(max(0, total - self.arguments["num_layers"]), total)))

    def _batch(self, rows: list):
        """(numbers, mask, what to learn), filled up to the longest row. What was filled up is not learned."""
        longest = max(map(len, rows))
        numbers = [row + [0] * (longest - len(row)) for row in rows]
        mask = [[1] * len(row) + [0] * (longest - len(row)) for row in rows]
        learn = [row + [-100] * (longest - len(row)) for row in rows]
        return {"input_ids": self.torch.tensor(numbers, device="cuda"),
                "attention_mask": self.torch.tensor(mask, device="cuda"),
                "labels": self.torch.tensor(learn, device="cuda")}

    def _loss(self, model, rows: list, size: int, most: int = 0) -> float:
        """The mean over all tokens, not over the batches."""
        total = count = 0
        model.eval()
        with self.torch.no_grad():
            for number, at in enumerate(range(0, len(rows), size)):
                if most and number >= most:
                    break
                batch = rows[at:at + size]
                tokens = sum(len(row) - 1 for row in batch)
                total += float(model(**self._batch(batch)).loss) * tokens
                count += tokens
        return total / max(count, 1)

    def _save_adapter(self, model, path: Path) -> None:
        """Beside and renamed: a save that was cut off never has the name of a whole one."""
        from safetensors.torch import save_file
        state = {name: value.detach().cpu().contiguous()
                 for name, value in self.peft.get_peft_model_state_dict(model).items()}
        fresh = path.with_name("unfinished")
        save_file(state, str(fresh))
        fresh.replace(path)

    def train(self, part: Path, steps: int, trained, tested) -> None:
        about, arguments = self.job.about, self.arguments
        self.torch.manual_seed(0)
        with self._fits():
            model, tokenizer = self._load()
            if runner._is_small(Path(about["model"])):
                model = self.peft.prepare_model_for_kbit_training(model, use_gradient_checkpointing=False)
            model = self.peft.get_peft_model(model, self._adapter(model))
            if about["resume"]:
                from safetensors.torch import load_file
                self.peft.set_peft_model_state_dict(model, load_file(str(self.job.folder / about["resume"])))
            data = self.job.folder / "data"
            rows = rows_of(data / "train.jsonl", tokenizer, arguments["max_seq_length"])
            if len(rows) < arguments["batch_size"]:
                raise JobError("few-examples")
            checks = rows_of(data / "valid.jsonl", tokenizer, arguments["max_seq_length"]) if about["has_test"] else []
            optimizer = self.torch.optim.AdamW([value for value in model.parameters() if value.requires_grad],
                                               lr=arguments["learning_rate"])
            losses = []
            for step, picked in enumerate(order(len(rows), arguments["batch_size"], steps, about["base"]), 1):
                model.train()
                loss = model(**self._batch([rows[number] for number in picked])).loss
                loss.backward()
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                losses.append(float(loss.detach()))
                if step % about["report_every"] == 0 or step == steps or not math.isfinite(losses[-1]):
                    trained(step, sum(losses) / len(losses), self._peak())
                    losses = []
                if step % about["save_every"] == 0 or step == steps:
                    if checks:
                        tested(step, self._loss(model, checks, arguments["batch_size"], 25))
                    if step % about["save_every"] == 0:
                        self._save_adapter(model, part / ("%07d_adapters.safetensors" % step))
            self._save_adapter(model, part / self.FINAL_ADAPTER)
            self._settings = model.peft_config["default"].to_dict()

    def write_adapter_settings(self, folder: Path) -> None:
        """PEFT's names, so that the adapter can be used outside Cybertron too; without the path of the model."""
        (folder / self.FINAL_ADAPTER).rename(folder / "adapter_model.safetensors")
        settings = getattr(self, "_settings", None)
        if settings is None:                        # nothing was left to train: the settings a new one would get
            with self._fits():
                settings = self._adapter(self._load()[0]).to_dict()
        settings = {key: sorted(value) if isinstance(value, set) else value for key, value in settings.items()}
        settings.update(base_model_name_or_path=None, inference_mode=True)
        (folder / "adapter_config.json").write_text(json.dumps(settings, indent=2, default=str), encoding="utf-8")

    # -- the other tools -----------------------------------------------------------------------------------------

    def evaluate(self) -> tuple:
        with self._fits():
            model, tokenizer = self._load(self.job.about["adapter"])
            rows = rows_of(self.job.folder / "data" / "test.jsonl", tokenizer, self.arguments["max_seq_length"])
            if not rows:
                raise JobError("few-examples")
            return self._loss(model, rows, self.arguments["batch_size"]), self._peak()

    def _save(self, folder: Path, model, tokenizer, bits: int = 0) -> float:
        model.save_pretrained(str(folder), safe_serialization=True)
        tokenizer.save_pretrained(str(folder))
        if bits:                                    # where models.py looks for the size of a weight
            path = folder / "config.json"
            config = json.loads(path.read_text(encoding="utf-8"))
            config.setdefault("quantization_config", {})["bits"] = bits
            path.write_text(json.dumps(config), encoding="utf-8")
        return self._peak()

    def _bits(self) -> int:
        about = self._config().get("quantization_config") or {}
        return 8 if about.get("load_in_8bit") else 4 if about else 0

    def fuse(self, folder: Path) -> float:
        with self._fits():
            model, tokenizer = self._load(self.job.about["adapter"])
            return self._save(folder, model.merge_and_unload(), tokenizer, self._bits())

    def quantize(self, folder: Path, bits: int) -> float:
        with self._fits():
            model, tokenizer = self._load(bits=bits)
            return self._save(folder, model, tokenizer, bits)

    def unpack(self, folder: Path) -> float:
        """Full weights again, for the GGUF converter."""
        with self._fits():
            model, tokenizer = self._load()
            return self._save(folder, model.dequantize(), tokenizer)


def _practice_memory(job: runner.Job) -> dict:
    """Take half as much again as the lowered limit, on the card and without PyTorch's own limit: the guard outside has
    to end this."""
    import time
    try:
        import torch
    except ImportError:
        raise JobError("no-mlx") from None
    step, held = 64 * hostgpu.MB, []
    for _ in range(math.ceil(job.about["memory_gb"] * 1.5 * hostgpu.GB / step)):
        held.append(torch.ones(step // 4, dtype=torch.float32, device="cuda"))
        time.sleep(0.01)
    time.sleep(60)
    return {}


def card_check() -> str:
    """A small piece of work for the card. "" or what failed, for the log."""
    try:
        import torch
        if not torch.cuda.is_available():
            return "PyTorch does not see the card"
        values = torch.arange(1024, dtype=torch.float32, device="cuda")
        right = float((values * 2 + 1).sum()) == 1024.0 * 1024.0
        import bitsandbytes  # noqa: F401
    except Exception as error:
        return "%s: %s" % (type(error).__name__, error)
    return "" if right else "the card gave a wrong result"


def main(words: list) -> int:
    if words == ["card"]:
        problem = card_check()
        print(problem or "card ok", flush=True)
        return 1 if problem else 0
    # This process does one job and ends. The steps of the tools are in runner.py and ask for their engine by this name.
    runner._Mlx = _Torch
    runner._WORK["practice-memory"] = _practice_memory
    return runner.main(Path(words[0]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
