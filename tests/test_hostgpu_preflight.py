"""The test of a Mac: its nine steps, with the stand-in for MLX-LM, on a Mac in the real protected space."""
from __future__ import annotations

import re
import sys

import pytest

from cybertron_common import hostgpu
from cybertron_hostgpu import preflight, runner, sandbox
from test_hostgpu_runner import job_line, make_fakes, own_tools

mac = pytest.mark.skipif(sys.platform != "darwin", reason="the protected space is part of macOS")
MAC = {"name": "Apple M2 Pro", "memory_gb": 32, "gpu_cores": 19, "usable": True, "reason": ""}


@pytest.fixture
def bench(tmp_path):
    home = tmp_path / "gpu"
    home.mkdir()
    return preflight.Bench(own=own_tools(make_fakes(tmp_path / "fakes")), home=home, detect=lambda: dict(MAC),
                           make=job_line, packages=())


@pytest.fixture
def quick(monkeypatch):
    """Without the self-test and the GPU: the other steps work everywhere."""
    good = sandbox.Report(tuple(sandbox.Check(name, True, "") for name in (*sandbox.CHECKS, "works")))
    monkeypatch.setattr(sandbox, "self_test", lambda *a, **k: good)
    monkeypatch.setattr(sandbox, "gpu_test", lambda *a, **k: "")


@mac
def test_all_steps_for_real(bench):
    if sandbox.metal_check():
        pytest.skip("this Mac offers no GPU")
    seen = []
    result = preflight.run(bench, lambda *at: seen.append(at))
    assert result["passed"], result["steps"][-1]
    assert [step["name"] for step in result["steps"]] == [
        "mac", "files", "network", "sandbox", "gpu", "memory guard", "time guard", "training", "pause"]
    assert [at[:2] for at in seen] == [(n, 10) for n in range(1, 10)]
    assert result["failure"] == "" and result["gpu_seconds"] > 3
    assert list(bench.home.iterdir()) == []


def test_steps_without_the_mac_parts(bench, quick):
    result = preflight.run(bench, lambda *at: None)
    assert result["passed"], result["steps"][-1]


def failed(bench):
    result = preflight.run(bench, lambda *at: None)
    last = result["steps"][-1]
    assert not result["passed"] and not last["ok"] and all(step["ok"] for step in result["steps"][:-1])
    assert result["failure"] in hostgpu.FAILURES and list(bench.home.iterdir()) == []
    return last, result["failure"]


def test_a_mac_that_cannot_train(bench, quick):
    bench.detect = lambda: {**MAC, "usable": False, "reason": "This Mac has too little memory to train models."}
    last, _ = failed(bench)
    assert (last["name"], last["text"]) == ("mac", "This Mac has too little memory to train models.")


def test_missing_and_changed_files(bench, quick, tmp_path, monkeypatch):
    bench.packages = ("surely-not-installed",)
    last, word = failed(bench)
    assert (last["name"], word) == ("files", "mismatch") and "surely-not-installed" in last["detail"]
    bench.packages = ()
    copy = tmp_path / "share" / "cybertron_hostgpu"
    copy.mkdir(parents=True)
    (copy / "runner.py").write_text("something else")
    bench.share = (copy,)
    assert failed(bench)[0]["name"] == "files"
    # A package one file of which was changed after it was installed.
    bench.share = ()
    site = tmp_path / "site"
    (site / "thing-1.dist-info").mkdir(parents=True)
    (site / "thing.py").write_text("changed")
    (site / "thing-1.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: thing\nVersion: 1\n")
    (site / "thing-1.dist-info" / "RECORD").write_text("thing.py,sha256=%s,7\n" % ("A" * 43))
    monkeypatch.syspath_prepend(str(site))
    assert "thing: a file was changed" in failed(bench)[0]["detail"]


@pytest.mark.parametrize("bad, step", [("tcp", "network"), ("dns", "network"), ("works", "network"), ("ssh", "sandbox"),
                                       ("write", "sandbox")])
def test_self_test_is_told_in_two_steps(bench, quick, monkeypatch, bad, step):
    report = sandbox.Report(tuple(sandbox.Check(name, name != bad, "") for name in (*sandbox.CHECKS, "works")))
    monkeypatch.setattr(sandbox, "self_test", lambda *a, **k: report)
    last, word = failed(bench)
    assert (last["name"], word) == (step, "sandbox")


def test_gpu_that_does_not_work(bench, quick, monkeypatch):
    monkeypatch.setattr(sandbox, "gpu_test", lambda *a, **k: "no GPU was found")
    last, word = failed(bench)
    assert (last["name"], word, last["detail"]) == ("gpu", "test", "no GPU was found")


@pytest.mark.parametrize("blind, step", [("MEMORY", "memory guard"), ("TIME", "time guard")])
def test_guards_that_do_not_work(bench, quick, monkeypatch, blind, step):
    # A guard that sleeps looks like this: the job that had to be stopped ends well.
    monkeypatch.setattr(runner.Part, "run", lambda self, run=runner.Part.run: (True, "", {})
                        if self._about["tool"] == ("practice-memory" if blind == "MEMORY" else "practice-time")
                        else run(self))
    assert failed(bench)[0]["name"] == step


def test_training_that_does_not_work(bench, quick, monkeypatch):
    bench.own = sandbox.tools()
    try:
        import mlx_lm  # noqa: F401
        pytest.skip("MLX-LM is installed here")
    except ImportError:
        pass
    last, word = failed(bench)
    assert (last["name"], word) == ("training", "test") and "not installed" in last["detail"]


def test_words_are_plain():
    for _, title, good, bad, _, _ in preflight.CHECKS:
        for text in (title, good, bad):
            assert not re.search(r"bridge|grid|\bVM\b|Lima|socket|sandbox|/|terminal|MLX", text), text
