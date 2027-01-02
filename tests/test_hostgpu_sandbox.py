"""The protected space of GPU jobs: the profile's text, and the real sandbox-exec on a Mac.

The self-test only notes whether a private folder could be opened, and no test here opens one: the weaker profiles below
never allow reading in the home folder.
"""
from __future__ import annotations

import dataclasses
import os
import platform
import re
import subprocess
import sys
from pathlib import Path

import pytest

from cybertron_hostgpu import sandbox

mac = pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is part of macOS")
apple_gpu = pytest.mark.skipif(sys.platform != "darwin" or platform.machine() != "arm64", reason="needs an Apple chip")


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "gpu"
    folder.mkdir(mode=0o700)
    return folder


def weaker(*rules):
    """The command with more allowed at the end of the profile, where a later rule wins."""
    def make(own, job, module, *words, reads=()):
        line = sandbox.command(own, job, module, *words, reads=reads)
        line[2] += "\n" + "\n".join(rules)
        return line
    return make


def inside(job, code, *words, reads=()):
    own = sandbox.tools()
    text, values = sandbox.profile(own, job, reads)
    options = [word for name, value in values.items() for word in ("-D", "%s=%s" % (name, value))]
    return subprocess.run([sandbox.SANDBOX_EXEC, "-p", text, *options, str(own.start), "-I", "-B", "-c", code, *words],
                          cwd=job, env=sandbox.environment(job), capture_output=True, text=True, timeout=30)


# -- the text ------------------------------------------------------------------------------------------

def test_profile_denies_first_and_names_no_path(tmp_path):
    job = tmp_path / "a \"quoted\" (job)"
    job.mkdir()
    model = tmp_path / "model"
    model.mkdir()
    text, values = sandbox.profile(sandbox.tools(), job, (model,))
    rules = [line for line in text.splitlines() if line and not line.startswith(";")]
    assert rules[:3] == ["(version 1)", "(deny default)", "(deny network*)"]
    assert str(tmp_path) not in text and str(Path.home()) not in text and not re.search(r"@[A-Z]+@", text)
    assert values["JOB"] == str(job.resolve()) and str(model.resolve()) in values.values()
    assert set(re.findall(r'\(param "(\w+)"\)', text)) == set(values)
    assert "allow network" not in text and "allow default" not in text
    writing = [line for line in rules if "file-write" in line and line.startswith("(allow")]
    assert writing == ['(allow file-write-data (literal "/dev/null"))',
                       '(allow file-read* file-write* (subpath (param "JOB")))']


def test_links_are_resolved(tmp_path):
    real = tmp_path / "real"
    (real / "job").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real)
    _, values = sandbox.profile(sandbox.tools(), tmp_path / "link" / "job")
    assert values["JOB"] == str((real / "job").resolve())


def test_too_wide_folders_are_refused(tmp_path):
    for folder in ("/", "/usr"):
        with pytest.raises(sandbox.SandboxError):
            sandbox.profile(sandbox.tools(), tmp_path, (Path(folder),))


def test_a_shared_python_is_refused(monkeypatch):
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    with pytest.raises(sandbox.SandboxError):
        sandbox.tools()


def test_environment_is_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_TOKEN", "x")
    env = sandbox.environment(tmp_path)
    assert "SOME_TOKEN" not in env and env["HF_HUB_OFFLINE"] == env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["HOME"].startswith(str(tmp_path.resolve())) and env["TMPDIR"].startswith(str(tmp_path.resolve()))


def test_report_words():
    good = tuple(sandbox.Check(name, True, "") for name in (*sandbox.CHECKS, "works"))
    assert sandbox.Report(good).passed
    assert not sandbox.Report(good[1:]).passed              # a check without an answer has not passed
    assert not sandbox.Report(good, "broken").passed and not sandbox.Report(()).passed
    bad = tuple(dataclasses.replace(c, ok=c.name not in ("mail", "ssh")) for c in good)
    text = sandbox.Report(bad).text()
    assert "read your SSH keys" in text and "1 more" in text
    for said in (text, sandbox.Report(good).text(), sandbox.Report(()).text(), *sandbox.CHECKS.values()):
        assert not re.search(r"sandbox|socket|sysctl|/|Errno", said)


# -- the real one ----------------------------------------------------------------------------------------

@mac
def test_self_test_passes(home):
    key = home / "key"
    key.write_text("0" * 64)
    before = sorted(home.parent.rglob("*"))
    report = sandbox.self_test(sandbox.tools(), home, key=key)
    assert report.passed, report.detail()
    assert len(report.checks) == len(sandbox.CHECKS) + 1
    assert sorted(home.parent.rglob("*")) == before         # nothing is left behind
    assert str(Path.home()) not in report.detail()


@mac
@pytest.mark.parametrize("rules, noticed", [
    (["(allow network*)", "(allow file-read-metadata)"], {"tcp", "udp", "dns", "sockets", "own-sockets"}),
    (['(allow file-write* (subpath "/private/tmp"))'], {"write"}),
    (['(allow file-read* (subpath "/private/tmp"))'], {"shared"}),
    (["(allow mach-lookup)"], {"login-items", "open", "apple-events", "clipboard", "keychain"}),
    (["(allow lsopen)"], {"open"}),
    (["(allow job-creation)"], {"launcher"}),
    (["(allow appleevent-send)"], {"apple-events"}),
    (["(allow signal)"], {"signal"}),
    (["(allow process-info*)"], {"inspect"}),
    (["(allow sysctl-write)"], {"sysctl"}),
    (["(allow process-fork)", "(allow process-exec*)", '(allow file-read* (subpath "/usr/bin"))'],
     {"start", "execute"}),
])
def test_self_test_notices_an_open_door(home, rules, noticed):
    report = sandbox.self_test(sandbox.tools(), home, make=weaker(*rules))
    assert not report.passed
    assert noticed <= set(report.failed()), report.detail()


@mac
def test_self_test_notices_readable_gpu_files(home):
    # The parameter keeps the path out of the text here too.
    def make(own, job, module, *words, reads=()):
        return sandbox.command(own, job, module, *words, reads=(*reads, home))
    report = sandbox.self_test(sandbox.tools(), home, make=make)
    assert {"key", "home", "other-job"} <= set(report.failed()), report.detail()


@mac
def test_a_control_that_does_not_work_is_no_pass(home, monkeypatch):
    # Without the sandbox around the first process both sides say the same, and everything fails.
    report = sandbox.self_test(sandbox.tools(), home, make=lambda own, job, module, *words, reads=(): [
        sandbox.SANDBOX_EXEC, "-p", "(version 1)(syntax error", *sandbox.plain_command(own, module, *words)])
    assert not report.passed and report.problem


@mac
def test_model_is_readable_and_nothing_can_be_planted(tmp_path):
    job, model = tmp_path / "job", tmp_path / "model"
    job.mkdir()
    model.mkdir()
    (model / "config.json").write_text("{}")
    (tmp_path / "secret").write_text("x")
    (tmp_path / "way").symlink_to(tmp_path / "secret")
    done = inside(job, """
import os, sys
def tried(action):
    try: action()
    except PermissionError: return "refused"
    return "open"
model, outside = sys.argv[1:]
print(open(model + "/config.json").read(), tried(lambda: open(model + "/new", "w")),
      tried(lambda: os.symlink("/etc", "link")), tried(lambda: os.link(model + "/config.json", "hard")),
      tried(lambda: open(outside + "/secret")), tried(lambda: open(outside + "/way")), tried(os.fork),
      tried(lambda: os.listdir(outside)), tried(lambda: os.rename("../job", "../other")), os.environ.get("SSH_AUTH_SOCK"))
""", str(model.resolve()), str(tmp_path.resolve()), reads=(model,))
    assert done.stdout.split() == ["{}"] + ["refused"] * 8 + ["None"], done.stderr


@apple_gpu
def test_gpu_works_inside(tmp_path):
    problem = sandbox.metal_check()
    if problem == "no GPU was found":
        pytest.skip("this Mac (a virtual one?) offers no GPU")
    assert problem == ""
    assert sandbox.gpu_test(sandbox.tools(), tmp_path) == ""


@apple_gpu
@pytest.mark.parametrize("rule, words", [("mach-lookup", "compiler"), ("iokit-open-user-client", "no GPU was found")])
def test_gpu_rules_are_needed(tmp_path, rule, words):
    """The short list of the profile is not there for nothing."""
    if sandbox.metal_check():
        pytest.skip("this Mac offers no GPU")

    def make(own, job, module, *more, reads=()):
        line = sandbox.command(own, job, module, *more, reads=reads)
        line[2], count = re.subn(r"\(allow %s\n(    .*\n)+" % rule, "", line[2])
        assert count == 1
        return line
    assert words in sandbox.gpu_test(sandbox.tools(), tmp_path, make=make)
