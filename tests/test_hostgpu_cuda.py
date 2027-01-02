"""The Windows backend and its runner with stand-ins for PyTorch, Transformers, PEFT and safetensors.

The stand-ins have the names runner_cuda.py uses and prove only our own half. Nothing here ran against the real packages
or on a card. Jobs run in the real protected space of a Mac, or without one elsewhere (job_line).
"""
from __future__ import annotations

import json
import struct
import time

import pytest

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError
from cybertron_hostgpu import detect, models, preflight, runner, runner_cuda, sandbox, sandbox_linux, watchdog
from cybertron_hostgpu.backends import windows_cuda_wsl
from cybertron_hostgpu.backends.base import Places, owner_key
from test_hostgpu_runner import arguments, describe, job_line, own_tools

OWNER = owner_key("nova", "2027-01-01")
CARD = detect.Card(1, "NVIDIA GeForce RTX 4090", 24, 1000, "560.94")
FAKES = {
    "torch/__init__.py": '''
import contextlib
from . import cuda, optim
bfloat16, float32 = "bf16", "f32"
def manual_seed(n): pass
no_grad = contextlib.nullcontext
def tensor(rows, device):
    assert device == "cuda" and len({len(row) for row in rows}) == 1
    return rows
class Values:
    def __init__(self, n): self.n = n
    def __mul__(self, x): return self
    def __add__(self, x): return self
    def sum(self): return self.n * self.n
def arange(n, dtype, device): return Values(n)
def ones(n, dtype, device): return bytearray(b"1234") * n
''',
    "torch/cuda.py": '''
import types
class OutOfMemoryError(RuntimeError): pass
def is_available(): return True
def get_device_properties(n): return types.SimpleNamespace(total_memory=24 << 30)
def set_per_process_memory_fraction(part, n): assert 0 < part <= 1
def max_memory_allocated(): return 1 << 28
''',
    "torch/optim.py": '''
class AdamW:
    def __init__(self, values, lr): self.values = values; assert values and lr
    def step(self):
        for value in self.values: value.number += 1
    def zero_grad(self, set_to_none): pass
''',
    "bitsandbytes.py": "",
    "safetensors/__init__.py": "",
    "safetensors/torch.py": '''
import json, struct
def save_file(state, path):
    (value,) = state.values()
    head = json.dumps({"a": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    open(path, "wb").write(struct.pack("<Q", len(head)) + head + struct.pack("<f", value.number))
def load_file(path): return struct.unpack("<f", open(path, "rb").read()[-4:])[0]
''',
    "transformers.py": '''
import json, os, shutil, time
class Value:
    requires_grad = True
    def __init__(self, number): self.number = number
    def detach(self): return self
    cpu = contiguous = detach
class Loss(Value):
    def backward(self): time.sleep(0.002)
    def __float__(self): return float(self.number)
class Answer:
    def __init__(self, loss): self.loss = loss
class Model:
    def __init__(self, path, small): self.path, self.small, self.weight, self.adapter = path, small, Value(0.0), None
    def named_modules(self):
        return [("model.layers.%d.self_attn.%s" % (n, p), None) for n in range(2) for p in ("q_proj", "v_proj")]
    def parameters(self): return [self.weight]
    def train(self): pass
    eval = dequantize = lambda self: self
    def __call__(self, input_ids, attention_mask, labels):
        for row, mask, learn in zip(input_ids, attention_mask, labels):
            assert [x == -100 for x in learn] == [not x for x in mask]
        if any(99 in row for row in input_ids): return Answer(Loss(float("nan")))
        if any(98 in row for row in input_ids):
            import torch
            raise torch.cuda.OutOfMemoryError("x")
        return Answer(Loss(1.0))
    def save_pretrained(self, folder, safe_serialization):
        assert safe_serialization
        shutil.copyfile(self.path + "/model.safetensors", folder + "/model.safetensors")
        config = json.load(open(self.path + "/config.json"))
        if self.small: config["quantization_config"] = {"load_in_4bit": True}
        json.dump(dict(config, _name_or_path=self.path), open(folder + "/config.json", "w"))
    def merge_and_unload(self): return self
class AutoModelForCausalLM:
    @staticmethod
    def from_pretrained(path, use_safetensors, torch_dtype, device_map, trust_remote_code, local_files_only, quantization_config=None):
        assert use_safetensors and local_files_only and trust_remote_code is False and device_map == {"": 0}
        os.listdir(path)
        return Model(path, quantization_config)
class Tokenizer:
    eos_token_id, chat_template = 7, None
    def __init__(self, path): self.path = path
    def __call__(self, text, truncation, max_length, **more):
        return {"input_ids": ([99] if "NAN" in text else [98] if "HUGE" in text else []) + [1] * min(len(text), max_length - 1)}
    def save_pretrained(self, folder): shutil.copyfile(self.path + "/tokenizer.json", folder + "/tokenizer.json")
class AutoTokenizer:
    @staticmethod
    def from_pretrained(path, trust_remote_code, local_files_only):
        assert local_files_only and trust_remote_code is False
        return Tokenizer(path)
class BitsAndBytesConfig:
    def __init__(self, **more): self.more = more
''',
    "peft.py": '''
import json
class LoraConfig:
    def __init__(self, **more):
        assert more["target_modules"] == ["q_proj", "v_proj"] and more["layers_to_transform"]
        self.more = more
    def to_dict(self): return dict(self.more, target_modules=set(self.more["target_modules"]), base_model_name_or_path="/private/x")
def get_peft_model(model, config): model.peft_config = {"default": config}; return model
def prepare_model_for_kbit_training(model, use_gradient_checkpointing): return model
def get_peft_model_state_dict(model): return {"lora": model.weight}
def set_peft_model_state_dict(model, state): model.weight.number = state
class PeftModel:
    @staticmethod
    def from_pretrained(model, folder, is_trainable, local_files_only):
        if "r" not in json.load(open(folder + "/adapter_config.json")): raise ValueError("x")
        open(folder + "/adapter_model.safetensors").close()
        return model
''',
}


@pytest.fixture(scope="module")
def own(tmp_path_factory):
    folder = tmp_path_factory.mktemp("fakes")
    for name, text in FAKES.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return own_tools(folder.resolve())


@pytest.fixture(scope="module")
def model(tmp_path_factory):
    folder = tmp_path_factory.mktemp("models") / "tiny"
    models.make_tiny_model(folder)
    return folder


@pytest.fixture
def job(tmp_path):
    folder = tmp_path / "job"
    fill(folder)
    return folder


def fill(folder, text="an example", rows=4):
    (folder / "data").mkdir(parents=True, exist_ok=True)
    for name in ("train", "valid", "test"):
        (folder / "data" / (name + ".jsonl")).write_text((json.dumps({"text": text}) + "\n") * rows)


def part(own, folder, about, **more):
    return runner_cuda.Part(own, folder, about, **{"seconds": 60, "every": 0.05, "make": job_line, **more})


# -- the data ------------------------------------------------------------------------------------------------

def test_order_goes_on_where_it_was():
    whole = list(runner_cuda.order(7, 2, 10, 0))
    assert len(whole) == 10 and whole == list(runner_cuda.order(7, 2, 4, 0)) + list(runner_cuda.order(7, 2, 6, 4))
    assert len({number for picked in whole[:3] for number in picked}) == 6          # nothing twice in one turn
    assert whole[:3] != whole[3:6]


def test_the_three_forms_of_a_dataset(tmp_path):
    class Tokenizer:
        eos_token_id, chat_template = 7, ""
        seen: list = []

        def __call__(self, text, **more):
            self.seen.append((text, more.get("add_special_tokens", True)))
            return {"input_ids": [1, 2, 3]}

        def apply_chat_template(self, messages, tokenize):
            return "<%s>" % messages[-1]["content"]
    path = tmp_path / "d.jsonl"
    path.write_text('{"text": "a"}\n{"prompt": "p", "completion": "c"}\n{"messages": [{"role": "assistant", "content": "m"}]}\n')
    one = Tokenizer()
    assert runner_cuda.rows_of(path, one, 10) == [[1, 2, 3, 7]] * 3
    assert [text for text, _ in one.seen] == ["a", "user: p\nassistant: c", "assistant: m"]
    one.chat_template, one.seen = "x", []
    runner_cuda.rows_of(path, one, 3)
    assert one.seen == [("a", True), ("<c>", False), ("<m>", False)]


# -- the guard ---------------------------------------------------------------------------------------------------

def guard(tmp_path, used, **more):
    return runner_cuda.Guard(1, tmp_path, **{"memory_gb": 2, "seconds": 60, "members": lambda group: [1],
                                             "footprint": lambda pid: (1, 1), "free": lambda: 1 << 50, "used": used, **more})


def test_the_guard_sees_the_card(tmp_path):
    values = [1000, 2900, 3100]
    one = guard(tmp_path, lambda: values.pop(0), before=1000)
    assert one.look() == "" and one.look() == "" and one.look() == watchdog.MEMORY % 2
    assert one.peak_gb == pytest.approx(2100 / 1024, abs=0.01)


def test_a_guard_that_sees_nothing_ends_the_job(tmp_path):
    one = guard(tmp_path, lambda: -1)
    assert [one.look() for _ in range(3)] == ["", "", runner_cuda.BLIND]


def test_no_job_when_the_card_cannot_be_measured(own, job):
    one = part(own, job, describe("practice-time", {}), used=lambda: -1)
    assert one.run() == (False, runner_cuda.BLIND, {}) and not (job / "log.txt").exists()


# -- whole jobs ------------------------------------------------------------------------------------------------------

def last(path):
    return struct.unpack("<f", path.read_bytes()[-4:])[0]


def test_training_pause_and_resume(own, model, job):
    given = arguments(iters=10, num_layers=1)
    about = describe("gpu_lora_train", given, model=str(model), save_every=1, report_every=1, hold=4, has_test=True)
    one = part(own, job, about, reads=(model,))
    one._on_progress = lambda report: one.end() if report.get("step", 0) > 4 else None
    assert one.run()[:2] == (False, ""), one.log
    step, path = runner.saves(job)[0]
    assert step == 4 and last(path) == 4.0
    runner.clear(job, keep_saves=True)
    fill(job)
    seen = []
    two = part(own, job, describe("gpu_lora_train", given, model=str(model), save_every=1, report_every=1, base=4,
                                  resume=str(path.relative_to(job)), has_test=True), reads=(model,), on_progress=seen.append)
    worked, _, metrics = two.run()
    assert worked, two.log
    assert metrics["train_loss"] == metrics["test_loss"] == 1.0 and seen[-1]["step"] == 10
    assert sorted(file.name for file in (job / "out").iterdir()) == ["adapter_config.json", "adapter_model.safetensors"]
    assert last(job / "out" / "adapter_model.safetensors") == 10.0              # 4 and then 6, nothing twice
    settings = json.loads((job / "out" / "adapter_config.json").read_text())
    assert settings["target_modules"] == ["q_proj", "v_proj"] and settings["layers_to_transform"] == [1]
    assert settings["base_model_name_or_path"] is None
    assert models.inspect(job / "out", "adapter")


def test_nothing_left_to_train(own, model, job):
    save = job / "saves" / "0" / "0000010_adapters.safetensors"
    save.parent.mkdir(parents=True)
    head = json.dumps({"a": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    save.write_bytes(struct.pack("<Q", len(head)) + head + b"\0" * 4)
    one = part(own, job, describe("gpu_lora_train", arguments(iters=10), model=str(model), base=10,
                                  resume="saves/0/0000010_adapters.safetensors"), reads=(model,))
    assert one.run()[0], one.log
    assert models.inspect(job / "out", "adapter")


@pytest.mark.parametrize("text, reason", [("NAN", "not-finite"), ("HUGE", "card-memory")])
def test_plain_reasons(own, model, job, text, reason):
    fill(job, text)
    one = part(own, job, describe("gpu_lora_train", arguments(), model=str(model)), reads=(model,))
    assert one.run()[:2] == (False, runner_cuda.REASONS[reason]), one.log


def test_without_the_packages_it_says_so(model, job):
    one = part(sandbox.tools(), job, describe("gpu_lora_train", arguments(), model=str(model)), reads=(model,))
    assert one.run()[:2] == (False, runner_cuda.REASONS["no-mlx"])
    assert "Mac" not in "".join(runner_cuda.REASONS[word] for word in ("no-mlx", "card-memory"))


def test_evaluate_fuse_quantize(own, model, job, tmp_path):
    one = part(own, job, describe("gpu_evaluate", arguments("gpu_evaluate"), model=str(model)), reads=(model,))
    worked, _, metrics = one.run()
    assert worked and metrics["test_loss"] == 1.0, one.log
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text('{"r": 8}')
    (adapter / "adapter_model.safetensors").write_text("")
    for tool, bits in (("gpu_fuse", 16), ("gpu_quantize", 4)):
        runner.clear(job, keep_saves=False)
        one = part(own, job, describe(tool, arguments(tool), model=str(model), adapter=str(adapter) if tool == "gpu_fuse" else ""),
                   reads=(model, adapter))
        assert one.run()[0], one.log
        assert models.inspect(job / "out")["bits"] == bits
        assert "_name_or_path" not in (job / "out" / "config.json").read_text()
    (adapter / "adapter_config.json").write_text("{}")
    runner.clear(job, keep_saves=False)
    one = part(own, job, describe("gpu_fuse", arguments("gpu_fuse"), model=str(model), adapter=str(adapter)), reads=(model, adapter))
    assert one.run()[:2] == (False, runner_cuda.REASONS["adapter-fit"])


# -- the backend -------------------------------------------------------------------------------------------------------

@pytest.fixture
def backend(tmp_path, own, monkeypatch):
    places = Places(tmp_path / "data" / "gpu")
    for folder in (places.home, places.run, places.models, places.datasets, places.jobs, places.outputs, places.incoming):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    one = windows_cuda_wsl.WindowsCudaBackend(places)
    monkeypatch.setattr(one, "_own", lambda: own)
    monkeypatch.setattr(one, "_make", job_line)
    monkeypatch.setattr(one, "_used", lambda: 1000)
    monkeypatch.setattr(one, "watch_every", 0.05)
    monkeypatch.setattr(one, "self_test", lambda: "")
    monkeypatch.setattr(windows_cuda_wsl, "installed", lambda: dict.fromkeys(windows_cuda_wsl.PACKAGES, "1"))
    monkeypatch.setattr(detect, "nvidia_cards", lambda: [CARD])
    monkeypatch.setattr(detect, "system", lambda: "windows")
    models.make_tiny_model(places.models / "tiny")
    models.record(places.models / "tiny", "model")
    upload = places.incoming / "up"
    upload.write_text('{"text": "an example"}\n' * 4)
    one.import_dataset(upload, "data", OWNER)
    return one


def work(tool="gpu_lora_train", number=1, **given):
    base = {"gpu_lora_train": {"model": "tiny", "dataset": "data", "name": "mine", "iters": 20}}.get(tool, {"model": "tiny"})
    return {"id": "job-%d" % number, "owner": OWNER, "tool": tool, "resume": False, "finished_steps": 0, "memory_gb": 14,
            "seconds": 60, "arguments": hostgpu.check_arguments(tool, {**base, **given})}


def run(one, what):
    folder = one.places.jobs / OWNER / what["id"]
    folder.mkdir(parents=True, exist_ok=True)
    one.check(what)
    return one.start(what, folder, lambda data: None).wait(60)


def test_every_tool_once(backend):
    trained = run(backend, work())
    assert (trained["state"], trained["finished_steps"]) == ("done", 20), trained
    assert run(backend, work("gpu_evaluate", dataset="data", adapter="mine", number=2))["state"] == "done"
    assert run(backend, work("gpu_fuse", adapter="mine", name="whole", number=3))["state"] == "done"
    assert run(backend, work("gpu_quantize", model="whole", name="small", number=4))["state"] == "done"
    rows = {row["id"]: (row["bits"], row["fused"], row["billions"]) for row in backend.models(OWNER)}
    assert rows["small"][:2] == (4, True) and rows["small"][2] == rows["whole"][2] == rows["tiny"][2]


def test_pause_and_resume_through_the_backend(backend):
    what = work(iters=2000)
    folder = backend.places.jobs / OWNER / "job-1"
    folder.mkdir(parents=True)
    handle = backend.start(what, folder, lambda data: None)
    end = time.monotonic() + 40
    while not runner.saves(folder) and time.monotonic() < end:
        time.sleep(0.05)
    handle.pause()
    answer = handle.wait(0)
    assert answer["state"] == "paused" and answer["finished_steps"] >= 100
    done = backend.start({**what, "resume": True}, folder, lambda data: None).wait(60)
    assert done["state"] == "done" and done["finished_steps"] == 2000, done


def test_what_it_says_about_itself(backend, monkeypatch):
    found = backend.detect()
    assert found == {"name": CARD.name, "memory_gb": 24, "gpu_cores": 0, "usable": True, "reason": ""}
    assert "gpu_ollama_add" not in backend.tools() and not backend.capabilities()["ollama_add"]
    assert set(backend.capabilities()) == set(hostgpu.CAPABILITIES) and "560.94" in backend.fingerprint()
    monkeypatch.setattr(detect, "system", lambda: "linux")
    assert backend.detect()["reason"] == "Not available on this device yet."
    monkeypatch.setattr(detect, "system", lambda: "windows")
    monkeypatch.setattr(detect, "nvidia_cards", list)
    assert not backend.detect()["usable"] and backend.detect()["reason"] == detect.TEXTS["driver"]


def test_no_job_without_a_passed_self_test(backend, monkeypatch):
    monkeypatch.setattr(backend, "self_test", lambda: "The safety check did not pass.")
    assert run(backend, work())["error"] == "The safety check did not pass."
    with pytest.raises(HostGpuError):
        backend.check(work("gpu_ollama_add", model="tiny", name="x"))


def test_the_whole_test(backend, monkeypatch):
    """Nine steps with the stand-ins. The protected space of Linux is not here, so its answers are made up."""
    monkeypatch.setattr(windows_cuda_wsl, "PACKAGES", ())
    monkeypatch.setattr(windows_cuda_wsl, "installed", dict)
    inside = {**dict.fromkeys(sandbox_linux.CHECKS, "refused"), "works": "open"}
    answers = [inside]
    monkeypatch.setattr(sandbox_linux, "self_test", lambda *a, **k: sandbox_linux.judge(
        answers[0], dict.fromkeys(inside, "open"), sandbox_linux.HEARD))
    told, before = [], preflight.CHECKS
    result = backend.preflight(lambda *at: told.append(at))
    assert result["passed"], result["steps"][-1]
    assert [step["name"] for step in result["steps"]] == [step[0] for step in windows_cuda_wsl.STEPS] and len(told) == 9
    assert not [step["text"] for step in result["steps"] if "Mac" in step["text"]] and preflight.CHECKS is before
    answers[0] = {**inside, "windows": "open"}
    result = backend.preflight(lambda *at: None)
    assert (result["failure"], result["steps"][-1]["name"]) == ("sandbox", "network")


def test_no_step_speaks_of_a_mac():
    assert not [step[0] for step in windows_cuda_wsl.STEPS if "Mac" in " ".join(step[1:4]) or "macOS" in " ".join(step[1:4])]
