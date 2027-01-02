"""The runner: its closed description, what the service believes of a job's answers, and whole jobs with a stand-in for
MLX-LM, on a Mac in the real protected space. The stand-in has the names runner.py uses and proves only our own half;
the real package is checked by the contract test in test_hostgpu_mlx.py.

make_fakes(), own_tools() and job_line() are used by the other test_hostgpu_* files too.
"""
from __future__ import annotations

import dataclasses
import json
import struct
import sys
import threading
import time

import pytest

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError
from cybertron_hostgpu import models, runner, sandbox

FAKES = {
    "mlx/__init__.py": "",
    "mlx/core.py": '''
import types
float32 = "float32"
random = types.SimpleNamespace(seed=lambda n: None)
def set_memory_limit(n): assert isinstance(n, int)
def get_peak_memory(): return 1 << 28
def ones(shape, dtype): return bytearray(b"1234") * shape[0]
def eval(x): pass
''',
    "mlx/utils.py": "def tree_unflatten(pairs): return dict(pairs)\n",
    "mlx_lm/__init__.py": "",
    "mlx_lm/tuner/__init__.py": "",
    "mlx_lm/utils.py": '''
import json, os, shutil
class Part:
    def fuse(self): return "fused"
class Model:
    def __init__(self, path, adapter):
        self.path, self.adapter, self.new = path, adapter, None
    def named_modules(self): return [("a", Part())] if self.adapter else []
    def update_modules(self, new): self.new = new
class Tokenizer:
    def __init__(self, path): self.path = path
    def save_pretrained(self, folder):
        shutil.copyfile(self.path + "/tokenizer.json", folder + "/tokenizer.json")
        with open(folder + "/tokenizer_config.json", "w") as f: json.dump({"name_or_path": self.path, "x": 1}, f)
def load(path, tokenizer_config=None, adapter_path=None, lazy=False):
    assert tokenizer_config == {"trust_remote_code": False}
    os.listdir(path)
    if adapter_path: json.load(open(adapter_path + "/adapter_config.json"))["lora_parameters"]["rank"]
    return Model(path, adapter_path), Tokenizer(path)
def save_model(folder, model):
    shutil.copyfile(model.path + "/model.safetensors", str(folder) + "/model.safetensors")
    open(str(folder) + "/README.md", "w").write("card with " + model.path)
def save_config(config, config_path):
    json.dump(dict(config, _name_or_path="/private/x"), open(config_path, "w"))
def quantize_model(model, config, group, bits): return model, dict(config, quantization={"group_size": group, "bits": bits})
def dequantize_model(model): return model
''',
    "mlx_lm/lora.py": '''
import json, struct, time
CONFIG_DEFAULTS = {"seed": 0, "iters": 1000, "save_every": 100}
def weights(path, value):
    head = json.dumps({"a": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    open(path, "wb").write(struct.pack("<Q", len(head)) + head + struct.pack("<f", value))
def train_model(args, model, train, valid, callback):
    assert args.data and args.lora_parameters["rank"] and args.learning_rate and args.optimizer == "adam"
    start = 0.0
    if args.resume_adapter_file:
        start = struct.unpack("<f", open(args.resume_adapter_file, "rb").read()[-4:])[0]
    json.dump({"model": args.model}, open(args.adapter_path + "/adapter_config.json", "w"))
    callback.on_val_loss_report({"iteration": 1, "val_loss": 3.5})
    for step in range(1, args.iters + 1):
        time.sleep(0.002)
        if step % args.steps_per_report == 0 or step == args.iters:
            loss = float("nan") if "NAN" in train[0] else 2.0 / step
            callback.on_train_loss_report({"iteration": step, "train_loss": loss, "peak_memory": 0.25})
        if step % args.save_every == 0:
            weights(args.adapter_path + "/%07d_adapters.safetensors" % step, start + step)
            weights(args.adapter_path + "/adapters.safetensors", start + step)
    weights(args.adapter_path + "/adapters.safetensors", start + args.iters)
''',
    "mlx_lm/tuner/callbacks.py": "class TrainingCallback: pass\n",
    "mlx_lm/tuner/datasets.py": '''
import os
def load_dataset(args, tokenizer):
    return tuple(open(p).read().splitlines() if os.path.exists(p) else []
                 for p in (args.data + "/%s.jsonl" % n for n in ("train", "valid", "test")))
class CacheDataset(list): pass
''',
    "mlx_lm/tuner/trainer.py": '''
def evaluate(model, dataset, batch_size, num_batches, max_seq_length):
    assert num_batches == -1
    return 1.0
''',
}


def make_fakes(folder):
    for name, text in FAKES.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return folder.resolve()


def own_tools(fakes):
    """Our own tools, and the stand-in as one more package folder."""
    own = sandbox.tools()
    return dataclasses.replace(own, folders=(*own.folders, fakes), code=(*own.code, fakes))


def job_line(own, job, module, *words, reads=()):
    """The real protected space on a Mac; elsewhere the same command without it."""
    if sys.platform == "darwin":
        return sandbox.command(own, job, module, *words, reads=reads)
    return sandbox.plain_command(own, module, *words)


def arguments(tool="gpu_lora_train", **more):
    base = {"gpu_lora_train": {"model": "m", "dataset": "d", "name": "n"}, "gpu_evaluate": {"model": "m", "dataset": "d"},
            "gpu_fuse": {"model": "m", "adapter": "a", "name": "n"}, "gpu_quantize": {"model": "m", "name": "n"},
            "gpu_convert_gguf": {"model": "m", "name": "n"}}[tool]
    return hostgpu.check_arguments(tool, {**base, **more})


def describe(tool, given, **more):
    return runner.describe(tool, given, memory_gb=4, **more)


@pytest.fixture(scope="module")
def own(tmp_path_factory):
    return own_tools(make_fakes(tmp_path_factory.mktemp("fakes")))


@pytest.fixture(scope="module")
def model(tmp_path_factory):
    folder = tmp_path_factory.mktemp("models") / "tiny"
    models.make_tiny_model(folder)
    return folder


@pytest.fixture
def job(tmp_path):
    folder = tmp_path / "it's a \"job\""          # a name that would break a profile made by pasting
    (folder / "data").mkdir(parents=True)
    for name in ("train", "valid", "test"):
        (folder / "data" / (name + ".jsonl")).write_text('{"text": "a"}\n' * 4)
    return folder


def part(own, folder, about, **more):
    return runner.Part(own, folder, about, seconds=60, every=0.05, make=job_line, **more)


# -- the description -------------------------------------------------------------------------------

def test_description_is_closed():
    good = describe("gpu_lora_train", arguments(), model="/m")
    assert runner.check_description(json.loads(json.dumps(good))) == good
    for change in ({"command": "x"}, {"tool": "gpu_shell"}, {"model": "relative"}, {"base": -1}, {"base": True},
                   {"resume": "../../key"}, {"resume": "saves/0/../../x"}, {"save_every": 0}, {"format": 2},
                   {"arguments": {**arguments(), "config": "x"}}, {"arguments": {"model": "m"}}, {"has_test": 1},
                   {"hold": 5000}, {"memory_gb": "24"}, {"memory_gb": 0}):
        with pytest.raises(HostGpuError):
            runner.check_description({**good, **change})
    for key in good:
        with pytest.raises(HostGpuError):
            runner.check_description({k: v for k, v in good.items() if k != key})


# -- what a job says is not believed ------------------------------------------------------------------

def save(path, cut=0):
    head = json.dumps({"a": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]}}).encode()
    data = struct.pack("<Q", len(head)) + head + b"\0" * 8
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data[:len(data) - cut])


def test_saves_count_only_when_complete(tmp_path):
    save(tmp_path / "saves/0/0000100_adapters.safetensors")
    save(tmp_path / "saves/100/0000100_adapters.safetensors")
    save(tmp_path / "saves/100/0000200_adapters.safetensors", cut=1)
    save(tmp_path / "saves/0/adapters.safetensors")
    save(tmp_path / "elsewhere/0000900_adapters.safetensors")
    (tmp_path / "saves/0/0000800_adapters.safetensors").symlink_to(tmp_path / "elsewhere/0000900_adapters.safetensors")
    (tmp_path / "saves/700").symlink_to(tmp_path / "elsewhere")
    assert [step for step, _ in runner.saves(tmp_path)] == [200, 100]


def test_progress_and_result_are_cleaned(tmp_path):
    (tmp_path / "progress.jsonl").write_text(
        'rubbish\n{"step": 5, "steps": 10, "metrics": {"train_loss": 1.25, "evil": "text", "test_loss": NaN}}\n'
        '{"step": "7", "minutes_left": -1}\n{"step": 9')
    rows, at = runner.read_progress(tmp_path, 0)
    assert rows == [{"step": 5, "steps": 10, "metrics": {"train_loss": 1.25}}, {"metrics": {}}]
    with open(tmp_path / "progress.jsonl", "a") as file:
        file.write("}\n")
    assert runner.read_progress(tmp_path, at)[0] == [{"step": 9, "metrics": {}}]
    (tmp_path / "result.json").write_text('{"ok": false, "reason": "click http://example.com"}')
    assert runner.read_result(tmp_path) == (False, "other", {})
    (tmp_path / "result.json").unlink()
    (tmp_path / "result.json").symlink_to("/etc/hosts")
    assert runner.read_result(tmp_path) == (False, "other", {})


# -- whole jobs with the stand-in ------------------------------------------------------------------------

def test_training_saves_and_reports(own, model, job):
    seen = []
    one = part(own, job, describe("gpu_lora_train", arguments(iters=250), model=str(model), has_test=True),
               reads=(model,), on_progress=seen.append)
    worked, reason, metrics = one.run()
    assert worked, one.log
    assert reason == "" and metrics["train_loss"] > 0 and metrics["test_loss"] == 3.5 and metrics["examples"] == 4
    assert metrics["peak_memory_gb"] == one.peak_gb > 0
    assert seen[-1]["step"] == seen[-1]["steps"] == 250
    assert [step for step, _ in runner.saves(job)] == [200, 100]
    assert sorted(path.name for path in (job / "out").iterdir()) == ["adapter_config.json", "adapters.safetensors"]
    assert "/" not in (job / "out" / "adapter_config.json").read_text()       # MLX-LM's own file holds our paths


def test_only_the_two_newest_saves_stay(own, model, job):
    one = part(own, job, describe("gpu_lora_train", arguments(iters=10), model=str(model), save_every=1,
                                         report_every=1), reads=(model,))
    assert one.run()[0], one.log
    assert [step for step, _ in runner.saves(job)] == [10, 9]


def test_pause_and_resume_with_the_remaining_steps(own, model, job):
    about = describe("gpu_lora_train", arguments(iters=10), model=str(model), save_every=1, report_every=1, hold=4)
    one = part(own, job, about, reads=(model,))
    one._on_progress = lambda report: one.end() if report["step"] > 4 else None
    assert one.run()[:2] == (False, "")
    step, path = runner.saves(job)[0]
    assert step == 4 and one.group == 0
    seen = []
    runner.clear(job, keep_saves=True)
    (job / "data").mkdir()
    for name in ("train", "valid"):
        (job / "data" / (name + ".jsonl")).write_text('{"text": "a"}\n')
    two = part(own, job, describe("gpu_lora_train", arguments(iters=10), model=str(model), save_every=1,
                                         report_every=1, base=4, resume=str(path.relative_to(job))),
               reads=(model,), on_progress=seen.append)
    assert two.run()[0], two.log
    assert seen[-1]["step"] == 10 and runner.saves(job)[0][0] == 10
    # The stand-in adds the steps to the number in the file it goes on from: 4 and then 6, nothing twice.
    assert struct.unpack("<f", (job / "out" / "adapters.safetensors").read_bytes()[-4:])[0] == 10.0


def test_paused_after_the_last_save_needs_no_training(own, model, job):
    save(job / "saves/0/0000010_adapters.safetensors")
    one = part(own, job, describe("gpu_lora_train", arguments(iters=10), model=str(model), base=10,
                                         resume="saves/0/0000010_adapters.safetensors"), reads=(model,))
    assert one.run()[0], one.log


def test_plain_reasons(own, model, job):
    (job / "data" / "train.jsonl").write_text('{"text": "NAN"}\n' * 4)
    one = part(own, job, describe("gpu_lora_train", arguments(), model=str(model)), reads=(model,))
    assert one.run()[:2] == (False, runner.REASONS["not-finite"])
    (job / "data" / "train.jsonl").write_text('{"text": "a"}\n')
    one = part(own, job, describe("gpu_lora_train", arguments(batch_size=2), model=str(model)), reads=(model,))
    assert one.run()[:2] == (False, runner.REASONS["few-examples"])


def test_without_mlx_it_says_so(model, job):
    try:
        import mlx.core  # noqa: F401
        pytest.skip("MLX is installed here")
    except ImportError:
        pass
    one = part(sandbox.tools(), job, describe("gpu_lora_train", arguments(), model=str(model)), reads=(model,))
    assert one.run()[:2] == (False, runner.REASONS["no-mlx"])
    assert "No module named" in one.log


def test_evaluate_fuse_quantize(own, model, job, tmp_path):
    one = part(own, job, describe("gpu_evaluate", arguments("gpu_evaluate"), model=str(model)), reads=(model,))
    worked, _, metrics = one.run()
    assert worked, one.log
    assert metrics["test_loss"] == 1.0 and metrics["perplexity"] == pytest.approx(2.7183, abs=1e-3)
    assert models.inspect(job / "out", "report")
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text('{"lora_parameters": {"rank": 8}}')
    for tool, bits in (("gpu_fuse", 16), ("gpu_quantize", 4)):
        runner.clear(job, keep_saves=False)
        one = part(own, job, describe(tool, arguments(tool), model=str(model),
                                             adapter=str(adapter) if tool == "gpu_fuse" else ""), reads=(model, adapter))
        assert one.run()[0], one.log
        assert models.inspect(job / "out")["bits"] == bits
        for path in (job / "out").glob("*.json"):
            assert "/private/" not in path.read_text() and "name_or_path" not in path.read_text()


def test_gguf_converter_runs_in_the_same_process(own, model, job, tmp_path):
    converter = tmp_path / "converter"
    (converter / "packages").mkdir(parents=True)
    (converter / "packages" / "helper_of_converter.py").write_text("MAGIC = b'GGUF'\n")
    (converter / runner.CONVERTER).write_text(
        "import sys, helper_of_converter as h\n"
        "assert sys.argv[2] == '--outfile' and sys.argv[4:6] == ['--outtype', 'f16']\n"
        "open(sys.argv[3], 'wb').write(h.MAGIC + b'0000')\n")
    about = describe("gpu_convert_gguf", arguments("gpu_convert_gguf"), model=str(model), converter=str(converter))
    one = part(own, job, about, reads=(model, converter))
    assert one.run()[0], one.log
    assert models.inspect(job / "out", "gguf")
    runner.clear(job, keep_saves=False)
    one = part(own, job, {**about, "converter": ""}, reads=(model,))
    assert one.run()[:2] == (False, runner.REASONS["no-converter"])


def test_a_part_ended_before_its_start_never_starts(own, model, job):
    one = part(own, job, describe("gpu_lora_train", arguments(), model=str(model)), reads=(model,))
    one.end()
    assert one.run() == (False, "", {}) and not (job / "log.txt").exists()


def test_end_from_another_thread(own, job):
    one = part(own, job, describe("practice-time", {}))
    timer = threading.Timer(0.5, one.end)
    timer.start()
    began = time.monotonic()
    assert one.run()[:2] == (False, "")
    assert time.monotonic() - began < 10
