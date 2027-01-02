"""The protected space on Linux: its command line, its filter in a small interpreter, and how the self-test judges.

The real one is tried only where bubblewrap is installed on a 64-bit PC; WSL and a card were never there.
"""
from __future__ import annotations

import os
import platform
import re
import struct
import sys

import pytest

from cybertron_hostgpu import sandbox, sandbox_linux

real = pytest.mark.skipif(sys.platform != "linux" or platform.machine() != "x86_64" or not os.path.exists(sandbox_linux.BWRAP),
                          reason="needs bubblewrap on a 64-bit Linux PC")


def good():
    inside = {**dict.fromkeys(sandbox_linux.CHECKS, "refused"), "works": "open"}
    return inside, dict.fromkeys(inside, "open")


# -- the command line ---------------------------------------------------------------------------------------

def test_only_the_job_can_be_written(tmp_path):
    job, model = tmp_path / "a \"job\"", tmp_path / "model"
    job.mkdir()
    model.mkdir()
    line = sandbox_linux.command(sandbox.tools(), job, "some.module", "word", reads=(model,), card=2)
    assert line[0] == "/usr/bin/bwrap"
    for word in ("--unshare-user", "--unshare-net", "--unshare-pid", "--unshare-ipc", "--disable-userns", "--die-with-parent"):
        assert word in line
    assert line[line.index("--cap-drop") + 1] == "ALL"
    writable = [line[at + 1] for at, word in enumerate(line) if word in ("--bind", "--bind-try")]
    assert writable == [str(job.resolve())]
    readable = [line[at + 1] for at, word in enumerate(line) if word.startswith("--ro-bind")]
    assert str(model.resolve()) in readable and not {"/", "/usr", "/usr/bin", "/etc", "/home", "/mnt", "/run", "/tmp"} & set(readable)
    assert [line[at + 1] for at, word in enumerate(line) if word.startswith("--dev-bind")] == ["/dev/dxg"]
    assert line.index("--remount-ro") > line.index("--bind")
    assert line[line.index("CUDA_VISIBLE_DEVICES") + 1] == "2"
    assert "--new-session" not in line          # the guard outside finds the job by its process group
    assert line[-2:] == ["some.module", "word"]


def test_the_filter_is_set_before_the_module_is_loaded():
    boot = sandbox_linux._BOOT
    assert boot.index("sandbox_linux.seal()") < boot.index("runpy.run_module")


def test_too_wide_folders_are_refused(tmp_path):
    for folder in ("/", "/usr"):
        with pytest.raises(sandbox.SandboxError):
            sandbox_linux.command(sandbox.tools(), tmp_path, "m", reads=(folder,))


@pytest.mark.skipif(sys.platform == "linux", reason="it would close this process")
def test_no_filter_means_no_job():
    with pytest.raises(sandbox.SandboxError):
        sandbox_linux.seal()


# -- the filter ------------------------------------------------------------------------------------------------

def decide(number, first=0, machine=sandbox_linux.AUDIT_X86_64):
    """What the kernel would do: the few instructions the program uses."""
    data = struct.pack("<IIQ6Q", number, machine, 0, first, 0, 0, 0, 0, 0)
    rows, at, value = sandbox_linux.filter_rows(), 0, 0
    while True:
        code, yes, no, operand = rows[at]
        at += 1
        if code == 0x20:
            value = struct.unpack_from("<I", data, operand)[0]
        elif code == 0x06:
            return operand
        else:
            at += yes if {0x15: value == operand, 0x35: value >= operand, 0x45: bool(value & operand)}[code] else no


def test_what_the_filter_refuses():
    refused = sandbox_linux.REFUSE | 1
    for name, number in sandbox_linux.REFUSED.items():
        assert decide(number) == refused, name
        assert decide(number | 0x40000000) == refused, name            # the same call by its second number
    assert decide(56, 0x11) == refused                                 # a process
    assert decide(56, 0x3D0F00) == sandbox_linux.ALLOW                 # a thread
    assert decide(56, 0x10000000) == refused                           # a new namespace
    assert decide(435) == sandbox_linux.REFUSE | 38                    # "not known": then clone is used
    for number in (0, 1, 2, 9, 16, 202, 231, 257):                     # read, write, open, mmap, ioctl, futex, exit_group, openat
        assert decide(number) == sandbox_linux.ALLOW
    assert decide(0, machine=0x40000003) == sandbox_linux.KILL         # 32-bit calls have other numbers
    assert len(sandbox_linux.filter_rows()) < 4096


# -- the self-test -----------------------------------------------------------------------------------------------

def test_a_pass_needs_every_answer():
    inside, outside = good()
    assert sandbox_linux.judge(inside, outside, sandbox_linux.HEARD).passed
    for name in sandbox_linux.CHECKS:
        for bad in ("open", "no answer", "ECONNREFUSED", "ended with 0"):
            report = sandbox_linux.judge({**inside, name: bad}, outside, sandbox_linux.HEARD)
            assert not report.passed and report.failed() == [name], (name, bad)
        assert not sandbox_linux.judge(inside, {**outside, name: "ENOENT"}, sandbox_linux.HEARD).passed
    assert not sandbox_linux.judge(inside, outside, sandbox_linux.HEARD - {"abstract"}).passed
    assert not sandbox_linux.judge({}, {}, sandbox_linux.HEARD).passed


def test_hidden_files_are_refused_ones_but_a_hidden_listener_is_not():
    inside, outside = good()
    for name in sandbox_linux.FILES:
        assert sandbox_linux.judge({**inside, name: "ENOENT"}, outside, sandbox_linux.HEARD).passed
    assert sandbox_linux.judge({**inside, "write": "ENOENT, EROFS"}, outside, sandbox_linux.HEARD).passed
    assert not sandbox_linux.judge({**inside, "write": "ENOENT, open"}, outside, sandbox_linux.HEARD).passed
    for name in ("tcp", "windows", "sockets", "hidden-sockets", "start"):
        assert not sandbox_linux.judge({**inside, name: "ENOENT"}, outside, sandbox_linux.HEARD).passed


def test_report_words():
    inside, outside = good()
    passed = sandbox_linux.judge(inside, outside, sandbox_linux.HEARD)
    failed = sandbox_linux.judge({**inside, "windows": "open", "udp": "open"}, outside, sandbox_linux.HEARD)
    assert "send something over the network" in failed.text() and "1 more" in failed.text()
    for said in (passed.text(), failed.text(), sandbox_linux.Report((), "broken").text(), *sandbox_linux.CHECKS.values()):
        assert not re.search(r"Mac|sandbox|socket|WSL|/|Errno", said)


def test_the_doors_are_made_and_taken_away(tmp_path):
    """Without the protected space everything is open, so the test has to fail, and it leaves nothing behind."""
    def unprotected(own, job, module, *words, reads=()):
        return sandbox.plain_command(own, module, *words)
    home = tmp_path / "gpu"
    home.mkdir()
    report = sandbox_linux.self_test(sandbox.tools(), home, make=unprotected)
    assert not report.passed
    assert {"tcp", "udp", "sockets", "write", "key", "home", "other-job", "start", "fork"} <= set(report.failed())
    assert list(home.iterdir()) == []


@real
def test_the_real_one(tmp_path):
    report = sandbox_linux.self_test(sandbox.tools(), tmp_path)
    assert report.passed, report.detail()
