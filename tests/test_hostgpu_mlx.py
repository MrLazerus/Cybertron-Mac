"""The Mac backend with a stand-in for MLX-LM, and the contract test against the real one.

The contract test is the part that matters before a release: it runs only where MLX-LM is installed, and until it has
run once, every name in runner._Mlx is an assumption.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
from pathlib import Path

import pytest

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError
from cybertron_hostgpu import models, runner, sandbox
from cybertron_hostgpu.backends import load, mac_mlx
from cybertron_hostgpu.backends.base import Places, owner_key
from test_hostgpu_ollama import FakeOllama
from test_hostgpu_runner import job_line, make_fakes, own_tools

OWNER, OTHER = owner_key("nova", "2027-01-01"), owner_key("nova", "2027-01-02")
REAL = importlib.util.find_spec("mlx_lm") is not None
mac = pytest.mark.skipif(sys.platform != "darwin", reason="needs a Mac")


@pytest.fixture
def backend(tmp_path, monkeypatch):
    places = Places(tmp_path / "cybertron" / "gpu")
    for folder in (places.home, places.run, places.models, places.datasets, places.jobs, places.outputs, places.incoming):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    one = mac_mlx.MacMlxBackend(places)
    fakes = make_fakes(tmp_path / "fakes")
    monkeypatch.setattr(one, "_own", lambda: own_tools(fakes))
    monkeypatch.setattr(one, "_make", job_line)
    monkeypatch.setattr(one, "watch_every", 0.05)
    monkeypatch.setattr(mac_mlx, "installed", lambda: {"mlx": "1", "mlx-lm": "1"})
    if sys.platform != "darwin":
        monkeypatch.setattr(one, "self_test", lambda: "")
    models.make_tiny_model(places.models / "tiny")
    models.record(places.models / "tiny", "model", title="Tiny")
    upload(one, "data")
    return one


def upload(one, name, rows=4, owner=OWNER):
    path = one.places.incoming / "up"
    path.write_text('{"text": "an example"}\n' * rows)
    return one.import_dataset(path, name, owner)


def job(tool="gpu_lora_train", owner=OWNER, number=1, **given):
    base = {"gpu_lora_train": {"model": "tiny", "dataset": "data", "name": "mine", "iters": 20}}.get(tool, {"model": "tiny"})
    return {"id": "job-%d" % number, "owner": owner, "tool": tool, "resume": False, "finished_steps": 0, "memory_gb": 24,
            "seconds": 60, "arguments": hostgpu.check_arguments(tool, {**base, **given})}


def run(one, what, seen=None):
    folder = one.places.jobs / what["owner"] / what["id"]
    folder.mkdir(parents=True, exist_ok=True)
    one.check(what)
    handle = one.start(what, folder, (seen if seen is not None else []).append)
    answer = handle.wait(60)
    assert answer is not None and handle.group == 0
    return answer


def test_from_dataset_to_ollama(backend):
    """Every tool once, each on what the one before made."""
    seen = []
    trained = run(backend, job(), seen)
    assert (trained["state"], trained["result"], trained["finished_steps"]) == ("done", "mine", 20), trained
    assert seen[-1]["step"] == 20 and trained["metrics"]["peak_memory_gb"] > 0
    tested = run(backend, job("gpu_evaluate", dataset="data", adapter="mine", number=2))
    assert tested["state"] == "done" and tested["metrics"]["perplexity"] > 1 and tested["result"] == "job-2"
    assert run(backend, job("gpu_fuse", adapter="mine", name="whole", number=3))["state"] == "done"
    assert run(backend, job("gpu_quantize", model="whole", name="small", number=4))["state"] == "done"
    assert [(row["id"], row["bits"], row["fused"]) for row in backend.models(OWNER)] == [
        ("tiny", 16, False), ("small", 4, True), ("whole", 16, True)]
    converter = backend.places.home / "converter"
    converter.mkdir()
    (converter / runner.CONVERTER).write_text("import sys; open(sys.argv[3], 'wb').write(b'GGUF0000')\n")
    assert backend.capabilities()["gguf"] and "gpu_convert_gguf" in backend.tools()
    backend._tested = time.monotonic()
    assert run(backend, job("gpu_convert_gguf", model="small", name="file", number=5))["state"] == "done"
    assert {(row["id"], row["kind"]) for row in backend.results(OWNER)} == {
        ("mine", "adapter"), ("job-2", "report"), ("whole", "model"), ("small", "model"), ("file", "gguf")}
    assert backend.results(OTHER) == [] and [row["id"] for row in backend.models()] == ["tiny"]
    fake = FakeOllama()
    try:
        backend.ollama_port = fake.port
        added = run(backend, job("gpu_ollama_add", model="file", name="nova-helper", number=6))
        assert (added["state"], added["result"]) == ("done", "nova-helper") and "nova-helper:latest" in fake.models
        assert backend.ollama_add(OWNER, "whole", "nova-whole") == {"name": "nova-whole"}
        with pytest.raises(HostGpuError, match="already has"):
            backend.check(job("gpu_ollama_add", model="file", name="nova-helper"))
        with pytest.raises(HostGpuError, match="Convert it to GGUF"):
            backend.check(job("gpu_ollama_add", model="small", name="x"))
        with pytest.raises(HostGpuError, match="Fuse its adapter"):
            backend.check(job("gpu_ollama_add", model="tiny", name="x"))
    finally:
        fake.close()


def test_pause_and_resume(backend):
    what = job(iters=3000)
    folder = backend.places.jobs / OWNER / "job-1"
    folder.mkdir(parents=True)
    handle = backend.start(what, folder, lambda data: None)
    end = time.monotonic() + 40
    while not runner.saves(folder) and time.monotonic() < end:
        time.sleep(0.05)
    assert handle.wait(0) is None and handle.group > 1
    handle.pause()
    answer = handle.wait(0)
    assert answer["state"] == "paused" and answer["finished_steps"] >= 100 and answer["error"] == ""
    seen = []
    again = {**what, "resume": True, "arguments": dict(what["arguments"]), "finished_steps": answer["finished_steps"]}
    done = backend.start(again, folder, seen.append).wait(60)
    assert done["state"] == "done" and done["finished_steps"] == 3000, done
    assert all(row["step"] > answer["finished_steps"] for row in seen)


def test_paused_before_the_first_save_starts_from_zero(backend):
    folder = backend.places.jobs / OWNER / "job-1"
    folder.mkdir(parents=True)
    handle = backend.start(job(iters=3000), folder, lambda data: None)
    handle.pause()                          # also while it is still preparing
    assert handle.wait(0)["state"] == "paused" and handle.wait(0)["finished_steps"] == 0
    done = backend.start({**job(iters=5), "resume": True}, folder, lambda data: None).wait(60)
    assert done["state"] == "done" and done["finished_steps"] == 5


def test_stop(backend):
    folder = backend.places.jobs / OWNER / "job-1"
    folder.mkdir(parents=True)
    handle = backend.start(job(iters=5000), folder, lambda data: None)
    while not handle.group:
        time.sleep(0.01)
    handle.stop()
    assert handle.wait(0)["state"] == "cancelled" and backend.results(OWNER) == []


def test_limits_reach_the_guard(backend):
    assert run(backend, {**job(iters=5000), "seconds": 1})["error"] == "Stopped: the job took longer than it is allowed."
    backend._lowered["mine"] = 0.001
    assert "memory" in run(backend, job(iters=5000))["error"]
    assert backend.results(OWNER) == []


def test_what_cannot_work_is_refused_at_once(backend):
    run(backend, job())
    upload(backend, "short", rows=1)
    upload(backend, "theirs", owner=OTHER)
    for what, words in (
            (job(model="nothing", name="a"), "no model"), (job(dataset="nothing", name="a"), "no dataset"),
            (job(dataset="theirs", name="a"), "no dataset"), (job(model="mine", name="a"), "no model"),
            (job(name="mine"), "already something"), (job(name="tiny"), "already something"),
            (job(dataset="short", batch_size=2, name="a"), "too few"),
            (job(name="a", test_dataset="short", batch_size=2), "too few"),
            ({**job(name="a"), "memory_gb": 1}, "would need about"),
            (job("gpu_fuse", adapter="tiny", name="a"), "no adapter"), (job("gpu_fuse", owner=OTHER, adapter="mine", name="a"),
                                                                        "no adapter")):
        with pytest.raises(HostGpuError, match=words):
            backend.check(what)
    with pytest.raises(HostGpuError, match="does not work"):
        backend.check(job("gpu_convert_gguf", name="a"))


def test_adapter_of_another_model(backend):
    run(backend, job())
    models.make_tiny_model(backend.places.models / "second")
    models.record(backend.places.models / "second", "model")
    with pytest.raises(HostGpuError, match="does not fit"):
        backend.check(job("gpu_fuse", model="second", adapter="mine", name="a"))


def test_a_changed_model_is_not_used(backend):
    weights = backend.places.models / "tiny" / "model.safetensors"
    data = bytearray(weights.read_bytes())
    data[-1] ^= 1
    weights.write_bytes(data)
    answer = run(backend, job())
    assert answer["state"] == "failed" and "changed since" in answer["error"]
    (backend.places.models / "tiny" / "extra.py").write_text("x")
    assert backend.models() == []
    with pytest.raises(HostGpuError, match="program code"):
        backend.check(job())


def test_no_job_without_a_passed_self_test(backend, monkeypatch):
    monkeypatch.setattr(backend, "self_test", lambda: "The safety check did not pass.")
    answer = run(backend, job())
    assert (answer["state"], answer["error"]) == ("failed", "The safety check did not pass.")
    assert not (backend.places.jobs / OWNER / "job-1" / "job.json").exists()


def test_an_output_that_is_not_allowed_is_not_kept(backend, monkeypatch):
    def bad_files(folder, kind):
        raise HostGpuError("The model contains program code.")
    monkeypatch.setattr(models, "files", bad_files)
    made = backend.places.home / "out"
    made.mkdir()
    with pytest.raises(HostGpuError):
        backend._keep(made, backend.places.outputs / OWNER / "x", "model")
    assert not (backend.places.outputs / OWNER / "x").exists()


def test_artifact(backend, tmp_path):
    run(backend, job())
    path = backend.artifact(OWNER, "mine", "adapters.safetensors")
    assert path.read_bytes()
    for owner, result, file in ((OWNER, "mine", "other.json"), (OTHER, "mine", "adapters.safetensors"),
                                (OWNER, "mine", "../_mine.json"), ("..", "mine", "x"), (OWNER, "..", "x")):
        with pytest.raises(HostGpuError):
            backend.artifact(owner, result, file)
    path.unlink()
    path.symlink_to("/etc/hosts")
    with pytest.raises(HostGpuError):
        backend.artifact(OWNER, "mine", "adapters.safetensors")
    (backend.places.outputs / OTHER).symlink_to(backend.places.outputs / OWNER)
    with pytest.raises(HostGpuError):
        backend.results(OTHER)


def test_without_mlx_everything_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(mac_mlx, "installed", dict)
    one = load("mac-mlx", Places(tmp_path))
    assert isinstance(one, mac_mlx.MacMlxBackend)
    assert one.tools() == [] and not any(one.capabilities().values())
    found = one.detect()
    assert not found["usable"] and found["reason"]
    if found["gpu_cores"]:
        assert found["reason"] == mac_mlx.NEEDS_TOOLS
        result = one.preflight(lambda *at: None)
        assert not result["passed"] and result["steps"][0]["text"] == mac_mlx.NEEDS_TOOLS


@mac
def test_this_mac(backend):
    found = backend.detect()
    assert found["memory_gb"] > 0 and found["name"]
    if found["gpu_cores"]:
        assert found["name"].startswith("Apple")
    shake = hostgpu.handshake(state="on", reason="", backend=backend.name, device=found, session="s", checked=None,
                              capabilities=backend.capabilities(), tools=backend.tools(), packages=backend.packages())
    assert "gpu_lora_train" in hostgpu.usable_tools(shake)
    assert backend.fingerprint() == backend.fingerprint() != ""


@mac
def test_self_test_with_the_places_of_a_service(backend):
    (backend.places.run / "key").write_text("0" * 64)
    assert backend.self_test() == ""
    assert backend.conformance_sandbox() is True


def test_conformance_jobs(backend):
    for kind in ("quick", "long", "memory"):
        tool, arguments = backend.conformance_job(kind, OWNER)
        backend.check(job(tool, **arguments))
    tool, arguments = backend.conformance_job("quick", OWNER)
    assert run(backend, job(tool, **arguments))["state"] == "done"
    for kind in ("pickle", "code"):
        tool, arguments = backend.conformance_job(kind, OWNER)
        with pytest.raises(HostGpuError, match="unsafe|program code"):
            backend.check(job(tool, **arguments))


@mac
def test_the_service_and_the_conformance_suite_with_this_backend(backend, monkeypatch):
    """Our two halves together, with the stand-in for MLX-LM. It says nothing about the real one."""
    monkeypatch.setattr(mac_mlx, "PACKAGES", ())            # the stand-in was not installed by anything
    monkeypatch.setattr(mac_mlx, "installed", dict)
    from cybertron_hostgpu.conformance import Suite
    from cybertron_hostgpu.service import Service
    if sandbox.metal_check():
        pytest.skip("this Mac offers no GPU")
    with tempfile.TemporaryDirectory(prefix="ck-", dir="/tmp") as folder:      # short: there are sockets in it
        backend.places = Places(Path(folder).resolve() / "gpu")
        backend.places.home.mkdir()
        service = Service(backend.places, backend, witness=lambda line: None, notifier=lambda key: True)
        try:
            result = service.test(lambda *at: None)
            assert result["passed"], result["steps"][-1]
            rows = Suite(service, 60).run()
        finally:
            service.off("test")
    bad = [(row["point"], row["name"], row["result"], row["detail"]) for row in rows if row["result"] != "ok"]
    assert not bad, "\n".join(map(str, bad))


# -- the contract with the real MLX-LM. NOT YET RUN: it was not installed where this was written. --------------------

@pytest.fixture
def real(tmp_path):
    if not REAL:
        pytest.skip("MLX-LM is not installed; the contract with it is NOT checked")
    model, job_folder = tmp_path / "tiny", tmp_path / "job"
    models.make_tiny_model(model)
    (job_folder / "data").mkdir(parents=True)
    for name in ("train", "valid", "test"):
        (job_folder / "data" / (name + ".jsonl")).write_text('{"text": "an example of some length"}\n' * 8)
    return model, job_folder


def real_part(folder, tool, arguments, model, reads=(), **more):
    about = runner.describe(tool, hostgpu.check_arguments(tool, arguments), model=str(model), memory_gb=16, **more)
    return runner.Part(sandbox.tools(), folder, about, seconds=300, reads=(model, *reads), every=0.1, make=job_line)


def test_contract_names(real):
    import inspect

    import mlx.core as mx
    import mlx_lm.lora as lora
    import mlx_lm.utils as utils
    from mlx_lm.tuner.callbacks import TrainingCallback
    from mlx_lm.tuner.datasets import CacheDataset, load_dataset  # noqa: F401
    from mlx_lm.tuner.trainer import evaluate
    assert callable(mx.set_memory_limit) and callable(mx.get_peak_memory)
    assert {"model", "data", "seed", "batch_size", "iters", "val_batches", "learning_rate", "steps_per_report",
            "steps_per_eval", "resume_adapter_file", "adapter_path", "save_every", "max_seq_length", "grad_checkpoint",
            "lora_parameters", "num_layers", "fine_tune_type", "optimizer"} <= set(lora.CONFIG_DEFAULTS)
    assert list(inspect.signature(lora.train_model).parameters)[:5] == ["args", "model", "train_set", "valid_set",
                                                                        "training_callback"]
    assert {"tokenizer_config", "adapter_path", "lazy"} <= set(inspect.signature(utils.load).parameters)
    assert {"model", "dataset", "batch_size", "num_batches", "max_seq_length"} <= set(
        inspect.signature(evaluate).parameters)
    for name in ("save_model", "save_config", "quantize_model", "dequantize_model"):
        assert callable(getattr(utils, name)), name
    for name in ("on_train_loss_report", "on_val_loss_report"):
        assert hasattr(TrainingCallback, name)


def test_contract_whole_way(real, tmp_path):
    """Ten steps with a pause after the fourth, and then every other tool on the result, in the real protected space."""
    model, folder = real
    arguments = {"model": "m", "dataset": "d", "name": "n", "iters": 10, "num_layers": 2, "max_seq_length": 128}
    seen = []
    one = real_part(folder, "gpu_lora_train", arguments, model, save_every=1, report_every=1, hold=4)

    def pause(report):
        seen.append(report)
        if report["step"] > 4:
            one.end()
    one._on_progress = pause
    assert one.run()[:2] == (False, ""), one.log
    assert runner.saves(folder)[0][0] == 4 and seen[-1]["metrics"]["train_loss"] > 0
    two = real_part(folder, "gpu_lora_train", arguments, model, save_every=1, report_every=1, base=4,
                    resume="saves/0/0000004_adapters.safetensors")
    worked, reason, metrics = two.run()
    assert worked, (reason, two.log)
    assert runner.saves(folder)[0][0] == 10 and metrics["train_loss"] > 0
    adapter = tmp_path / "adapter"
    (folder / "out").rename(adapter)
    assert models.inspect(adapter, "adapter")
    for tool, more, kind in (("gpu_evaluate", {"dataset": "d", "adapter": "a"}, "report"),
                             ("gpu_fuse", {"adapter": "a", "name": "n"}, "model"), ("gpu_quantize", {"name": "n"}, "model")):
        runner_folder = tmp_path / tool
        (runner_folder / "data").mkdir(parents=True)
        (runner_folder / "data" / "test.jsonl").write_text('{"text": "an example of some length"}\n' * 8)
        part = real_part(runner_folder, tool, {"model": "m", **more}, model, (adapter,),
                         adapter=str(adapter) if "adapter" in more else "")
        worked, reason, _ = part.run()
        assert worked, (tool, reason, part.log)
        found = models.inspect(runner_folder / "out", kind)
        if tool == "gpu_quantize":
            assert found["bits"] == 4
        for path in (runner_folder / "out").glob("*.json"):
            assert str(tmp_path) not in path.read_text()


def test_contract_a_model_file_is_never_code(real):
    """What models.CODE_KEYS is for: see which of them this MLX-LM would follow."""
    import inspect

    import mlx_lm.utils as utils
    source = inspect.getsource(utils)
    assert all(key in models.CODE_KEYS for key in ("model_file", "auto_map", "trust_remote_code") if key in source)


def test_contract_practice_memory_uses_the_gpu(real):
    _, folder = real
    about = runner.describe("practice-memory", {}, memory_gb=1)
    one = runner.Part(sandbox.tools(), folder, about, seconds=60, every=0.1, make=job_line)
    assert "memory" in one.run()[1]


def test_contract_settings_of_an_adapter_are_enough(real):
    """Our adapter_config.json is shorter than MLX-LM's: loading has to work with it. The whole way above loads it; this
    one pins what stands in it."""
    job_like = type("Job", (), {"about": {"memory_gb": 1}, "arguments": {"num_layers": 2, "rank": 8}})()
    assert json.dumps(runner._Mlx(job_like)._settings(), sort_keys=True) == (
        '{"fine_tune_type": "lora", "lora_parameters": {"dropout": 0.0, "rank": 8, "scale": 20.0}, "num_layers": 2}')
