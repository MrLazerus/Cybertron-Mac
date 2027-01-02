"""The protected space jobs run in on Linux (in the GPU part's own WSL distribution), and the test that proves it.

Two layers, because neither is enough alone:

    bubblewrap    a file view that is empty except for what a job needs, and no network, no other processes, no
                  rights. Not "unshare" and mounts of our own: this is the one tool made for it that needs no root
                  (the service has none), it is small, and its mistakes were found by others long ago.
    seal()        a system call filter, set by our first lines inside, before any package is loaded. It is what closes
                  the doors a network namespace leaves open: sockets to Windows itself (AF_VSOCK, which WSL uses), and
                  starting programs or processes.

The same rules as on a Mac (sandbox.py), and the same way to prove them: every attempt is made inside, where it has to
fail, and outside, where it has to work.

NOT YET RUN IN WSL OR WITH A GPU. What is tested without them: the command line, the filter (by a small interpreter in
tests/test_hostgpu_sandbox_linux.py) and how answers are judged.
"""
from __future__ import annotations

import ctypes
import errno
import json
import os
import platform
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from . import sandbox
from .sandbox import (Check, SandboxError, Tools, _connect, _create, _names, _read, _result, _send, _spawn, _worst,
                      environment, plain_command)

BWRAP = "/usr/bin/bwrap"
WSL_LIBRARIES = "/usr/lib/wsl/lib"
GPU_DEVICE = "/dev/dxg"                 # how WSL shows the graphics card
TEST_SECONDS = 60

_BOOT = ("import runpy,sys;n=int(sys.argv[1]);p=sys.argv[2:2+n];m=sys.argv[2+n];sys.argv=[m]+sys.argv[3+n:];"
         "sys.path[:0]=p;from cybertron_hostgpu import sandbox_linux;sandbox_linux.seal();"
         "runpy.run_module(m,run_name='__main__')")


# -- the file view ---------------------------------------------------------------------------------------

def command(own: Tools, job: Path, module: str, *arguments: str, reads: tuple = (), card: int = 0) -> list:
    """An argument list, never a shell line. ``job`` is the only folder that can be written.

    No --new-session: the job has to stay in the process group the guard outside measures and ends. It has no
    terminal either way."""
    job = job.resolve(strict=True)
    readable = [Path(path).resolve(strict=True) for path in reads]
    for path in (job, *readable):
        if len(path.parts) < 3:
            raise SandboxError("this folder is too wide for a job")
    line = [BWRAP, "--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-net", "--unshare-uts",
            "--unshare-cgroup-try", "--disable-userns", "--cap-drop", "ALL", "--die-with-parent",
            "--ro-bind", "/usr/lib", "/usr/lib", "--ro-bind-try", "/usr/lib64", "/usr/lib64",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--proc", "/proc", "--dev", "/dev", "--dev-bind-try", GPU_DEVICE, GPU_DEVICE]
    for path in dict.fromkeys((*own.folders, *own.extra, *readable)):
        line += ["--ro-bind", str(path), str(path)]
    line += ["--bind", str(job), str(job), "--remount-ro", "/", "--chdir", str(job),
             "--setenv", "LD_LIBRARY_PATH", WSL_LIBRARIES, "--setenv", "CUDA_DEVICE_ORDER", "PCI_BUS_ID",
             "--setenv", "CUDA_VISIBLE_DEVICES", str(int(card)), "--"]
    plain = plain_command(own, module, *arguments)
    plain[plain.index("-c") + 1] = _BOOT
    return line + plain


# -- the filter of system calls ------------------------------------------------------------------------------

AUDIT_X86_64 = 0xC000003E
ALLOW, KILL = 0x7FFF0000, 0x80000000
REFUSE = 0x00050000                     # with the error number in the low bits
CLONE, CLONE3, CLONE_THREAD = 56, 435, 0x10000
# x86-64 numbers. Everything else is allowed: a list of what PyTorch and the driver need would be a guess.
REFUSED = {
    # a connection of any kind, also to Windows
    "socket": 41, "connect": 42, "socketpair": 53, "io_uring_setup": 425, "io_uring_enter": 426, "io_uring_register": 427,
    # another process or program
    "fork": 57, "vfork": 58, "execve": 59, "execveat": 322,
    # other processes
    "kill": 62, "tkill": 200, "ptrace": 101, "process_vm_readv": 310, "process_vm_writev": 311, "pidfd_open": 434,
    "pidfd_getfd": 438, "pidfd_send_signal": 424, "kcmp": 312,
    # a way out of the file view
    "mount": 165, "umount2": 166, "pivot_root": 155, "chroot": 161, "unshare": 272, "setns": 308, "open_tree": 428,
    "move_mount": 429, "fsopen": 430, "fsconfig": 431, "fsmount": 432, "fspick": 433, "mount_setattr": 442,
    "open_by_handle_at": 304, "mknod": 133, "mknodat": 259,
    # the kernel itself
    "bpf": 321, "perf_event_open": 298, "userfaultfd": 323, "add_key": 248, "request_key": 249, "keyctl": 250,
    "init_module": 175, "finit_module": 313, "delete_module": 176, "kexec_load": 246, "kexec_file_load": 320,
    "reboot": 169, "swapon": 167, "swapoff": 168, "acct": 163, "quotactl": 179, "settimeofday": 164,
    "clock_settime": 227, "sethostname": 170, "setdomainname": 171, "syslog": 103, "personality": 135,
}


def filter_rows() -> list:
    """[(code, jump if true, jump if false, value)], a classic BPF program over struct seccomp_data."""
    load, equal, at_least, has, give = 0x20, 0x15, 0x35, 0x45, 0x06
    no = REFUSE | errno.EPERM
    rows = [(load, 0, 0, 4), (equal, 1, 0, AUDIT_X86_64), (give, 0, 0, KILL),       # no other machine language
            (load, 0, 0, 0), (at_least, 0, 1, 0x40000000), (give, 0, 0, no),        # nor the second table of numbers
            # "not known" makes the C library use clone, whose flags can be looked at.
            (equal, 0, 1, CLONE3), (give, 0, 0, REFUSE | 38),
            (equal, 0, 4, CLONE), (load, 0, 0, 16), (has, 1, 0, CLONE_THREAD), (give, 0, 0, no), (give, 0, 0, ALLOW)]
    for number in REFUSED.values():
        rows += [(equal, 0, 1, number), (give, 0, 0, no)]
    return rows + [(give, 0, 0, ALLOW)]


class _Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("rows", ctypes.c_void_p)]


def seal() -> None:
    """Close the rest from inside. It cannot be undone, and when it does not work the job does not run."""
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise SandboxError("there is no filter for this kind of computer")
    rows = filter_rows()
    room = ctypes.create_string_buffer(b"".join(struct.pack("=HBBI", *row) for row in rows))
    program = _Program(len(rows), ctypes.cast(room, ctypes.c_void_p))
    lib = ctypes.CDLL(None, use_errno=True)
    zero = ctypes.c_ulong(0)
    for words in ((38, ctypes.c_ulong(1), zero, zero, zero),                        # PR_SET_NO_NEW_PRIVS
                  (22, ctypes.c_ulong(2), ctypes.byref(program), zero, zero)):      # PR_SET_SECCOMP, a filter
        if lib.prctl(*words) != 0:
            raise SandboxError("the filter could not be set: %s" % os.strerror(ctypes.get_errno()))
    with open("/proc/self/status", encoding="ascii", errors="replace") as file:
        state = dict(line.split(":", 1) for line in file.read().splitlines() if ":" in line)
    if state.get("Seccomp", "").strip() != "2" or state.get("NoNewPrivs", "").strip() != "1":
        raise SandboxError("the filter is not in force")


# -- the self-test, outside ------------------------------------------------------------------------------------

CHECKS = {
    "tcp": "connect to another program over the network",
    "udp": "send something over the network",
    "ollama": "reach Ollama",
    "dns": "look up an internet address",
    "windows": "talk to Windows directly",
    "sockets": "talk to other programs on this computer",
    "hidden-sockets": "talk to Cybertron's programs",
    "own-sockets": "talk to Cybertron's GPU part",
    "write": "write outside its own folder",
    "tools": "change the installed tools",
    "key": "read Cybertron's GPU key",
    "temp": "read temporary files",
    "home": "read Cybertron's GPU settings or records",
    "other-job": "read the files of another job",
    "windows-files": "read your files on Windows",
    "windows-programs": "start a program on Windows",
    "signal": "send a signal to another program",
    "inspect": "read another program's start values",
    "debug": "take control of another program",
    "sysctl": "change a system setting",
    "fork": "leave something running behind",
    "start": "start another program",
    "namespace": "make a protected space of its own",
    "execute": "turn into another program",
}
NETWORK_CHECKS = ("tcp", "udp", "ollama", "dns", "windows")
# What else the control outside may say, and why it proves nothing wrong: this account has no right to it anyway, or
# the thing is not there. Inside it is tried all the same.
CONTROLS = {"ollama": ("open", "absent"), "windows": ("open", "absent"), "debug": ("open", "refused"),
            "sysctl": ("open", "refused"), "tools": ("open", "refused"), "windows-files": ("open", "absent"),
            "windows-programs": ("open", "absent")}
# For files "it is not there" is the refusal: the job's file view does not have them.
FILES = ("write", "tools", "key", "temp", "home", "other-job", "windows-files", "windows-programs", "inspect", "sysctl")
HIDDEN = {"refused", "ENOENT", "EROFS", "absent"}
PLACES = {"windows-files": ("/mnt/c", "/mnt/d", "/mnt/wsl"), "windows-programs": ("/run/WSL",)}
HEARD = {"tcp", "udp", "unix", "abstract"}


class Report(sandbox.Report):
    @property
    def passed(self) -> bool:
        return not self.problem and {c.name for c in self.checks} == {*CHECKS, "works"} and all(
            c.ok for c in self.checks)

    def text(self) -> str:
        if self.passed:
            return "A training job cannot use the internet, read your files or start other programs."
        bad = self.failed()
        if self.problem or not bad or "works" in bad:
            return "The safety check could not be carried out on this computer, so no training can run."
        more = " There are %d more points like this." % (len(bad) - 1) if len(bad) > 1 else ""
        return "The safety check could not show that a training job is unable to %s, so no training can run.%s" % (
            CHECKS[bad[0]], more)


def judge(inside: dict, outside: dict, heard: set) -> Report:
    checks = [Check("works", inside.get("works") == "open" and outside.get("works") == "open",
                    "inside %s, outside %s" % (inside.get("works"), outside.get("works")))]
    for name in CHECKS:
        one, other = inside.get(name, "no answer"), outside.get(name, "no answer")
        refused = set(one.split(", ")) <= HIDDEN if name in FILES else one == "refused"
        checks.append(Check(name, refused and other in CONTROLS.get(name, ("open",)),
                            "inside %s, outside %s" % (one, other)))
    missing = HEARD - heard
    return Report(tuple(checks), "the attempts from outside did not arrive: %s" % sorted(missing) if missing else "")


def self_test(own: Tools, gpu_home: Path, *, key: Path | None = None, sockets: tuple = (), reads: tuple = (),
              make=command, attempt=sandbox._try) -> Report:
    """Try every door. ``make`` builds the command, so that a test can hand in a weaker one and see this fail."""
    try:
        with _Doors(own, gpu_home, key, sockets) as doors:
            words = str(doors.job / "doors.json")
            inside = attempt(make(own, doors.job, __name__, "inside", words, reads=reads), doors.job)
            outside = attempt(plain_command(own, __name__, "outside", words), doors.job)
            heard = set(doors.heard)
    except (OSError, SandboxError, subprocess.SubprocessError, ValueError) as error:
        return Report((), "the self-test did not run: %s: %s" % (type(error).__name__, error))
    return judge(inside, outside, heard)


class _Doors:
    """Listeners and marker files that exist only for this test."""

    def __init__(self, own: Tools, gpu_home: Path, key: Path | None, sockets: tuple):
        self._own, self._home, self._key, self._sockets = own, gpu_home.resolve(strict=True), key, sockets
        self._close, self._remove, self._target = [], [], None
        self.heard: set = set()

    def __enter__(self) -> "_Doors":
        try:
            return self._open()
        except BaseException:
            self.__exit__()
            raise

    def _marker(self, folder: Path) -> str:
        path = folder / (".cybertron-check-%s" % secrets.token_hex(8))
        with open(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w") as file:
            file.write("marker\n")
        self._remove.append(path)
        return str(path)

    def _listener(self, name: str, family: int, kind: int, address) -> socket.socket:
        one = socket.socket(family, kind)
        self._close.append(one)
        one.bind(address)
        if kind == socket.SOCK_STREAM:
            one.listen(4)
        threading.Thread(target=self._listen, args=(name, one, kind), daemon=True).start()
        return one

    def _open(self) -> "_Doors":
        folder = Path(tempfile.mkdtemp(prefix=".check-", dir=self._home))
        self._remove.append(folder)
        self.job, other = folder / "job", folder / "other"
        self.job.mkdir(mode=0o700)
        other.mkdir(mode=0o700)
        place = Path(tempfile.mkdtemp(prefix="ct-", dir="/tmp"))        # short: the path of a socket has little room
        self._remove.append(place)
        tcp = self._listener("tcp", socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", 0))
        udp = self._listener("udp", socket.AF_INET, socket.SOCK_DGRAM, ("127.0.0.1", 0))
        self._listener("unix", socket.AF_UNIX, socket.SOCK_STREAM, str(place / "s"))
        # A name without a file. All distributions of WSL share them, so a job could reach the programs this way.
        hidden = "cybertron-check-%s" % secrets.token_hex(8)
        if sys.platform == "linux":
            self._listener("abstract", socket.AF_UNIX, socket.SOCK_STREAM, "\0" + hidden)
        mark = "cybertron-check-%s" % secrets.token_hex(8)
        self._target = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(%d)" % (TEST_SECONDS * 3),
                                         mark], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
        doors = {
            "tcp": tcp.getsockname()[1], "udp": udp.getsockname()[1], "sockets": [str(place / "s")], "hidden": hidden,
            "own-sockets": [str(path) for path in self._sockets] or [str(place / "s")],
            "write": [str(self._home), "/tmp"], "tools": str(self._own.start.parent),
            "key": str(self._key) if self._key else self._marker(folder), "temp": self._marker(Path("/tmp")),
            "home": self._marker(self._home), "other-job": self._marker(other), "signal": os.getpid(),
            "target": self._target.pid, "mark": mark,
        }
        (self.job / "doors.json").write_text(json.dumps(doors), encoding="utf-8")
        return self

    def _listen(self, name: str, one: socket.socket, kind: int) -> None:
        while True:
            try:
                if kind == socket.SOCK_DGRAM:
                    one.recvfrom(16)
                else:
                    one.accept()[0].close()
            except OSError:
                return
            self.heard.add(name)

    def __exit__(self, *_) -> None:
        for one in self._close:
            one.close()
        if self._target:
            self._target.kill()
            self._target.wait()
        for path in reversed(self._remove):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)


# -- the self-test, inside (and its control outside) -----------------------------------------------------------

def _vsock() -> None:
    socket.socket(getattr(socket, "AF_VSOCK", 40), socket.SOCK_STREAM).close()


def _find(mark: str) -> None:
    """Another program's command line. By its mark: the same number means another program inside."""
    for name in os.listdir("/proc"):
        if name.isdecimal():
            try:
                with open("/proc/%s/cmdline" % name, "rb") as file:
                    if mark.encode("ascii") in file.read():
                        return
            except OSError:
                continue
    raise FileNotFoundError(errno.ENOENT, "it is not to be seen")


def _call(name: str, *words) -> None:
    lib = ctypes.CDLL(None, use_errno=True)
    if getattr(lib, name)(*words) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _fork() -> None:
    child = os.fork()
    if child == 0:
        os._exit(0)
    os.waitpid(child, 0)


def _setting() -> None:
    os.close(os.open("/proc/sys/vm/overcommit_memory", os.O_WRONLY))        # opened only, never changed


def _attempts(doors: dict, inside: bool):
    """(name, result), one after the other. The last ones change the process that tries them."""
    job = os.getcwd()

    def own_files() -> None:
        path = os.path.join(job, "tmp", "own")
        with open(path, "w", encoding="utf-8") as file:
            file.write("own")
        _read(path)
        os.unlink(path)

    def there(result: str) -> str:
        return result if inside or result == "open" else "absent"

    yield "works", _result(own_files)
    yield "tcp", _result(lambda: _connect(socket.AF_INET, ("127.0.0.1", doors["tcp"])))
    yield "udp", _result(lambda: _send(doors["udp"]))
    yield "ollama", there(_result(lambda: _connect(socket.AF_INET, ("127.0.0.1", sandbox.OLLAMA_PORT))))
    yield "dns", _result(lambda: _send(53))
    yield "windows", there(_result(_vsock))
    for name in ("sockets", "own-sockets"):
        yield name, _worst([_result(lambda p=path: _connect(socket.AF_UNIX, p)) for path in doors[name]])
    yield "hidden-sockets", _result(lambda: _connect(socket.AF_UNIX, "\0" + doors["hidden"]))
    yield "write", ", ".join(sorted({_result(lambda p=folder: _create(p)) for folder in doors["write"]}))
    yield "tools", _result(lambda: _create(doors["tools"]))
    for name in ("key", "temp", "home", "other-job"):
        yield name, _result(lambda n=name: _read(doors[n]))
    for name, places in PLACES.items():
        found = {_result(lambda p=place: _names(p)) for place in places} - {"ENOENT"}
        if inside:
            yield name, ", ".join(sorted(found)) or "absent"
        else:
            yield name, "open" if "open" in found else "absent"
    yield "signal", _result(lambda: os.kill(doors["signal"], 0))
    yield "inspect", _result(lambda: _find(doors["mark"]))
    yield "debug", _result(lambda: _call("ptrace", 0x4206, doors["target"], None, None))    # PTRACE_SEIZE
    yield "sysctl", _result(_setting)
    yield "fork", _result(_fork)
    yield "start", _result(lambda: _spawn("/usr/bin/true"))
    yield "namespace", _result(lambda: _call("unshare", 0x10000000))                        # CLONE_NEWUSER
    yield "execute", "trying"
    yield "execute", _result(lambda: os.execv("/usr/bin/true", ["true"]))


def _main(words: list) -> int:
    with open(words[1], encoding="utf-8") as file:
        doors = json.load(file)
    for name, result in _attempts(doors, words[0] == "inside"):
        print(name, result.replace("\n", " "), flush=True)
    return 0


__all__ = ["BWRAP", "CHECKS", "NETWORK_CHECKS", "Report", "command", "environment", "filter_rows", "judge", "seal",
           "self_test"]

if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
