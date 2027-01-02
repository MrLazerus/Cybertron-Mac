"""The guard outside a job, with real processes that take memory, take long, or do not want to end."""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from cybertron_common.hostgpu import GB, MB
from cybertron_hostgpu import runner, sandbox, watchdog
from test_hostgpu_runner import job_line


def process(tmp_path, code):
    return watchdog.Process([sys.executable, "-c", code], tmp_path, dict(os.environ), tmp_path / "log.txt")


def guard(one, tmp_path, **more):
    return watchdog.Watchdog(one.group, tmp_path, **{"memory_gb": 4, "seconds": 60, "min_free_gb": 0, **more})


def test_memory_is_measured_and_stopped(tmp_path):
    one = process(tmp_path, "import os,time; x = bytearray(os.urandom(1 << 20)) * 400; time.sleep(60)")
    look = guard(one, tmp_path, memory_gb=0.2)
    began = time.monotonic()
    assert watchdog.run(one, look, every=0.1) == "Stopped: the job used more memory than it is allowed (0.2 GB)."
    assert time.monotonic() - began < 20 and look.peak > 200 * MB
    assert one.code() is not None and watchdog.members(one.group) == []


def test_time_is_stopped(tmp_path):
    one = process(tmp_path, "import time; time.sleep(60)")
    assert watchdog.run(one, guard(one, tmp_path, seconds=0.3), every=0.1) == watchdog.TIME
    assert one.code() is not None


def test_a_good_job_ends_by_itself(tmp_path):
    one = process(tmp_path, "print('hello')")
    ticks = []
    assert watchdog.run(one, guard(one, tmp_path), tick=lambda: ticks.append(1), every=0.05) == ""
    assert one.code() == 0 and (tmp_path / "log.txt").read_text() == "hello\n"


def test_a_process_of_the_group_counts_and_ends_too(tmp_path):
    one = process(tmp_path, "import subprocess,sys,time\n"
                            "subprocess.Popen([sys.executable, '-c', 'import os,time; x = bytearray(os.urandom(1 << 20)) "
                            "* 400; time.sleep(60)'])\ntime.sleep(60)")
    assert "memory" in watchdog.run(one, guard(one, tmp_path, memory_gb=0.2), every=0.1)
    end = time.monotonic() + 5
    while watchdog.members(one.group) and time.monotonic() < end:
        time.sleep(0.05)
    assert watchdog.members(one.group) == []


def test_sigterm_then_sigkill(tmp_path):
    one = process(tmp_path, "import signal,time; signal.signal(15, signal.SIG_IGN); print('ready', flush=True); "
                            "time.sleep(60)")
    end = time.monotonic() + 10
    while not (tmp_path / "log.txt").read_text() and time.monotonic() < end:
        time.sleep(0.02)
    began = time.monotonic()
    one.end(grace=0.5)
    assert 0.4 < time.monotonic() - began < 5 and one.code() == -9
    one.end()                       # again: nothing happens


def test_look_with_made_up_numbers(tmp_path):
    now, free, sizes = [0.0], [100 * GB], {7: (GB, GB), 8: (GB, 3 * GB)}
    look = watchdog.Watchdog(1, tmp_path, memory_gb=2, seconds=10, clock=lambda: now[0], members=lambda group: list(sizes),
                             footprint=sizes.get, free=lambda: free[0])
    assert look.look() == "" and look.peak_gb == 3.0            # exactly the limit is allowed; the peak is remembered
    free[0] = GB
    assert look.look() == watchdog.DISK
    now[0] = 10.1
    assert look.look() == watchdog.TIME
    sizes[9] = (1, 1)
    assert look.look() == "Stopped: the job used more memory than it is allowed (2 GB)."
    sizes.clear()
    now[0], free[0] = 0.0, 100 * GB
    assert [look.look() for _ in range(3)] == ["", "", watchdog.BLIND]


def test_log_is_not_written_through_a_link(tmp_path):
    (tmp_path / "log.txt").symlink_to(tmp_path / "other")
    with pytest.raises(OSError):
        process(tmp_path, "print(1)")
    assert not (tmp_path / "other").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the protected space is part of macOS")
def test_guard_works_around_the_real_sandbox(tmp_path):
    one = runner.Part(sandbox.tools(), tmp_path, runner.describe("practice-memory", {}, memory_gb=0.2), seconds=60,
                      every=0.1, make=job_line)
    assert one.run()[1] == watchdog.MEMORY % 0.2
    assert one.peak_gb >= 0.2


def test_a_job_ends_with_its_service(tmp_path):
    """The service is killed without a chance to end its job."""
    about = runner.describe("practice-time", {}, memory_gb=4)
    (tmp_path / "job").mkdir()
    code = ("import sys,pathlib; sys.path[:0] = %r\nfrom cybertron_hostgpu import runner, sandbox\n"
            "one = runner.Part(sandbox.tools(), pathlib.Path(sys.argv[1]), %r, seconds=60, every=0.05, "
            "make=lambda own, job, module, *words, reads=(): sandbox.plain_command(own, module, *words))\n"
            "import threading; threading.Thread(target=one.run, daemon=True).start()\n"
            "import time\nwhile not one.group: time.sleep(0.01)\ntime.sleep(0.5); print(one.group, flush=True); "
            "time.sleep(60)" % ([str(folder) for folder in sandbox.tools().code], about))
    service = subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "job")], stdout=subprocess.PIPE, text=True)
    group = int(service.stdout.readline())
    assert watchdog.members(group)
    service.kill()
    service.wait()
    end = time.monotonic() + 10
    while watchdog.members(group) and time.monotonic() < end:
        time.sleep(0.1)
    assert watchdog.members(group) == []
