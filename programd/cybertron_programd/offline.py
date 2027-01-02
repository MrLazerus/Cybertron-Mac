"""Run one command without any network, and with few places to write to (the Code tab, SPEC "Deviations", Code tab).

    python3 -I -S offline.py [--cybertron-offline=FILE] POLICY -- /bin/bash -lc "make test"
    python3 -I -S offline.py [--cybertron-offline=FILE] POLICY --check     prints "offline-ok"

FILE says that something may be left of the command. programd makes it before, and this process removes it when nothing is
left, as the last thing it does. By the option itself programd finds this process again, whoever started it.

POLICY is JSON: ``{"home": folder, "write": [folders], "hide": [files and folders]}``, all of them real paths.

A command of the coding agent that nobody was asked about must not be able to send anything, whatever it
is called and however it hides what it does. So it runs under a seccomp filter that it cannot take off,
and neither can anything it starts:

* ``socket()`` fails for every kind of socket but netlink (which only talks to the kernel). That covers
  TCP, UDP and raw sockets, and unix sockets too: through those, the program's own tool daemon, its X
  server or D-Bus could be asked to do the sending. Pipes and ``socketpair()`` work, the latter not for
  datagrams: such a pair could still be pointed at a unix socket.
* ``io_uring`` is off (it can make sockets without the system call), and so is taking an open socket out
  of another process (``ptrace``, ``pidfd_getfd``, ``process_vm_writev``).
* Landlock keeps it out of ``/proc/<pid>/fd`` and ``/proc/<pid>/mem`` of everything that was not started by it. Without
  that it could write into the input of a process with network, such as an MCP server.
* Landlock also lets it change files only below the folders in ``write`` (and use a few devices), and not read those in
  ``hide``. So it cannot leave something in a start file of the shell that a later command with network would run, and it
  gets no passwords and keys. Names of files can still be seen. /dev/shm is not open to it either: nobody would look there
  for what it leaves.
* System calls of another architecture (32-bit code) fail, so the numbers below cannot be gone around.
* ``no_new_privs`` is set, which the filter needs. ``sudo`` and other setuid programs then do nothing.
* Nothing of it is left when it ends. This process stays, outside the filter, as the parent of whatever the command
  starts and leaves behind (a "child subreaper"), and ends all of that with it. So no process of a command without
  network can wait for a later one with network and change a file under its hands. The filter keeps signals away from
  this process and from every thread of programd, and Landlock does the same where it can (version 6). This process goes
  on until nothing is left, also when programd has ended, and as long as it is there programd runs nothing with network.
  If it cannot do its work, it ends itself with SIGKILL. FILE then stays, which programd takes for the same.

The price: a test that opens a port on localhost fails as well. The agent then asks to run it with the network,
which is an approval card.

The filter is checked from inside before the command starts. If anything is not as expected, the command
does not run. Nothing but the standard library: this file is started on its own."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import platform
import signal
import socket
import stat
import struct
import sys
import time

FAILED = 125                    # exit code when the command was not started because the filter is not in place
CHECK_OK = "offline-ok"
MARK = "--cybertron-offline="

_PR_SET_NO_NEW_PRIVS, _PR_GET_NO_NEW_PRIVS, _PR_SET_SECCOMP, _MODE_FILTER = 38, 39, 22, 2
_PR_SET_PDEATHSIG, _PR_SET_CHILD_SUBREAPER = 1, 36
_LD_ABS, _JEQ, _JGE, _AND, _RET = 0x20, 0x15, 0x35, 0x54, 0x06
_ALLOW, _ERRNO = 0x7FFF0000, 0x00050000
_EPERM, _ENOSYS, _ENETUNREACH = 1, 38, 101          # Linux numbers
_AF_NETLINK = 16
_NR, _ARCH, _ARG0, _ARG1 = 0, 4, 16, 24    # offsets in struct seccomp_data (little endian: the low half comes first)

# machine -> (audit architecture, socket(), socketpair(), calls that are refused)
ARCHES = {
    "x86_64": (0xC000003E, 41, 53, (101, 311, 438, 424)),    # ptrace, process_vm_writev, pidfd_getfd, pidfd_send_signal
    "aarch64": (0xC00000B7, 198, 199, (117, 271, 438, 424)),
}
# machine -> (calls that send a signal to the process in their first argument: kill, tkill, tgkill, rt_sigqueueinfo,
# rt_tgsigqueueinfo; prlimit64; fcntl; ioctl)
_SIGNALS = {"x86_64": ((62, 200, 234, 129, 297), 302, 72, 16), "aarch64": ((129, 130, 131, 138, 240), 261, 25, 29)}
_OWNER_FCNTL = (8, 10, 15)              # F_SETOWN, F_SETSIG, F_SETOWN_EX: a signal when something happens to an open file
_OWNER_IOCTL = (0x8901, 0x8902)         # FIOSETOWN, SIOCSPGRP: the same
_GRACE_S = 0.7                          # for a command that is stopped; programd waits 1.5 s at least
_LANDLOCK_CREATE, _LANDLOCK_ADD, _LANDLOCK_RESTRICT = 444, 445, 446     # the same everywhere
_READ_FILE = 1 << 2
_WRITE_FILE, _TRUNCATE = 1 << 1, 1 << 14
# Remove folders and files, make folders, files, sockets, pipes and links, and move between folders.
_CHANGE_FOLDER = 1 << 4 | 1 << 5 | 1 << 7 | 1 << 8 | 1 << 9 | 1 << 10 | 1 << 12 | 1 << 13
_MAKE_DEVICES = 1 << 6 | 1 << 11        # never allowed
_CHANGE = _WRITE_FILE | _TRUNCATE | _CHANGE_FOLDER
_HANDLED = _READ_FILE | _CHANGE | _MAKE_DEVICES
_LANDLOCK_VERSION = 3           # the first one that knows about shortening a file
_LANDLOCK_SCOPES = 6            # the first one that can keep signals in
_SCOPE_SIGNAL = 1 << 1
_MAX_RULES = 20000
_MAX_TARGETS = 240              # a jump in the filter goes over 255 steps at most
# All that a command may write to in /dev. What is open already, such as its output, needs no permission.
_DEVICES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom", "/dev/tty", "/dev/ptmx", "/dev/pts")
IO_URING_SETUP = 425            # the same everywhere
X32_BIT = 0x40000000


def _by_argument(number: int, offset: int, values: list[int], found: tuple, other: tuple) -> list[tuple[int, int, int, int]]:
    """One answer for this call when an argument is one of ``values``, and another when it is not."""
    n = len(values)
    return [(_JEQ, 0, n + 3, number), (_LD_ABS, 0, 0, offset), *((_JEQ, n - at, 0, value) for at, value in enumerate(values)), other, found]


def build_filter(machine: str, guard: tuple[int, ...] = (), tasks: tuple[int, ...] = ()) -> list[tuple[int, int, int, int]]:
    """The program as (code, jump if true, jump if false, k). ``guard``: processes and groups that get no signals.
    ``tasks``: the threads of those processes. A signal to one of them is one to its process."""
    arch, sock, pair, refused = ARCHES[machine]
    deny = lambda errno: (_RET, 0, 0, _ERRNO | errno)       # noqa: E731
    out = [(_LD_ABS, 0, 0, _ARCH), (_JEQ, 1, 0, arch), deny(_EPERM), (_LD_ABS, 0, 0, _NR)]
    if machine == "x86_64":
        out += [(_JGE, 0, 1, X32_BIT), deny(_EPERM)]
    for number in refused:
        out += [(_JEQ, 0, 1, number), deny(_EPERM)]
    out += [(_JEQ, 0, 1, IO_URING_SETUP), deny(_ENOSYS)]
    allow = (_RET, 0, 0, _ALLOW)
    calls, prlimit, fcntl, ioctl = _SIGNALS[machine]
    targets = sorted({0xFFFFFFFF, *guard, *tasks, *(2**32 - pid for pid in guard)})       # everybody, one process or thread, its group
    if len(targets) > _MAX_TARGETS:
        raise OSError("the tool daemon has too many threads to keep signals away from")
    for number in calls:
        out += _by_argument(number, _ARG0, targets, deny(_EPERM), allow)
    out += _by_argument(prlimit, _ARG0, [0], allow, deny(_EPERM))                  # only its own limits
    out += _by_argument(fcntl, _ARG1, list(_OWNER_FCNTL), deny(_EPERM), allow)
    out += _by_argument(ioctl, _ARG1, list(_OWNER_IOCTL), deny(_EPERM), allow)
    # A pair of unix sockets, of the kinds that stay connected to each other (stream and seqpacket).
    out += [(_JEQ, 0, 8, pair), (_LD_ABS, 0, 0, _ARG0), (_JEQ, 0, 4, 1), (_LD_ABS, 0, 0, _ARG1), (_AND, 0, 0, 0xF),
            (_JEQ, 2, 0, 1), (_JEQ, 1, 0, 5), deny(_EPERM), (_RET, 0, 0, _ALLOW)]
    out += [(_JEQ, 0, 3, sock), (_LD_ABS, 0, 0, _ARG0), (_JEQ, 1, 0, _AF_NETLINK), deny(_ENETUNREACH)]
    out.append((_RET, 0, 0, _ALLOW))
    return out


class _Fprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def _prctl(*args: int) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    libc.prctl.restype = ctypes.c_int
    full = list(args) + [0] * (5 - len(args))
    return libc.prctl(*full)


def _sees_parent() -> bool:
    """Can this process look into the one that started it? Reading this link takes the permission that memory and
    open files need as well. (Listing ``fd`` does not: that is allowed to every process of the same user.)"""
    try:
        os.readlink("/proc/%d/exe" % os.getppid())
    except (PermissionError, FileNotFoundError):        # the latter with hidepid, as programd's service has it
        return False
    return True


def _readable(path: str, hide: list[str]):
    """Everything but ``hide``, in as few pieces as possible. Landlock can only allow, so a folder that has something
    hidden in it is allowed entry by entry. Links are left out: what they lead to is allowed, or not, where it is."""
    if path in hide:
        return
    if not any(h.startswith(path.rstrip("/") + "/") for h in hide):
        yield path
        return
    try:
        with os.scandir(path) as it:
            entries = [e.path for e in it if not e.is_symlink()]
    except OSError:                     # not for us to list: then nothing in it is allowed
        return
    for entry in entries:
        yield from _readable(entry, hide)


def rules_for(policy: dict) -> list[tuple[str, int]]:
    """What is allowed, as (path, rights)."""
    out = [(path, _READ_FILE) for path in _readable("/", policy["hide"])]
    out += [(path, _CHANGE) for path in policy["write"]]
    out += [(path, _WRITE_FILE | _TRUNCATE) for path in _DEVICES]
    if len(out) > _MAX_RULES:
        raise OSError("there are too many files in the home folder itself")
    return out


def ruleset(version: int) -> bytes:
    """What the domain is about: files, and from version 6 on also signals, which then stay in it."""
    return struct.pack("=QQQ", _HANDLED, 0, _SCOPE_SIGNAL) if version >= _LANDLOCK_SCOPES else struct.pack("=Q", _HANDLED)


def _contain(policy: dict, guard: tuple[int, ...] = ()) -> None:
    """Enter a Landlock domain: no looking into, or writing to, processes outside it, and files only as the policy
    says. Raises OSError."""
    if not _sees_parent():              # then the same answer afterwards would say nothing
        raise OSError("it cannot be checked whether other processes are shut off")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    def call(what: str, number: int, *args) -> int:
        got = libc.syscall(ctypes.c_long(number), *args)
        if got < 0:
            raise OSError(ctypes.get_errno(), "other processes could not be shut off (%s)" % what)
        return got
    version = call("version", _LANDLOCK_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint(1))
    if version < _LANDLOCK_VERSION:
        raise OSError("other processes could not be shut off (the kernel is too old)")
    what = ruleset(version)
    rules = call("create", _LANDLOCK_CREATE, ctypes.create_string_buffer(what, len(what)), ctypes.c_size_t(len(what)), ctypes.c_uint(0))
    try:
        for path, rights in rules_for(policy):
            try:
                place = os.open(path, getattr(os, "O_PATH", 0x200000) | os.O_NOFOLLOW | os.O_CLOEXEC)
            except OSError:             # gone, or not to be reached: then it is not allowed
                continue
            try:
                mode = os.fstat(place).st_mode
                if stat.S_ISLNK(mode):
                    continue
                if not stat.S_ISDIR(mode):
                    rights &= ~_CHANGE_FOLDER       # the kernel refuses these for a file
                rule = ctypes.create_string_buffer(struct.pack("=Qi", rights, place), 12)
                call("rule", _LANDLOCK_ADD, ctypes.c_int(rules), ctypes.c_int(1), rule, ctypes.c_uint(0))
            finally:
                os.close(place)
        call("restrict", _LANDLOCK_RESTRICT, ctypes.c_int(rules), ctypes.c_uint(0))
    finally:
        os.close(rules)
    # Asked here, because later the filter answers first.
    if version >= _LANDLOCK_SCOPES and any(_reached(pid) for pid in guard):
        raise OSError("signals still leave the domain")


def read_policy(text: str) -> dict:
    """ValueError when it is not what code.py sends."""
    policy = json.loads(text)
    if not isinstance(policy, dict) or set(policy) != {"home", "write", "hide"}:
        raise ValueError("not a policy")
    for path in (policy["home"], *policy["write"], *policy["hide"]):
        if not isinstance(path, str) or os.path.normpath(path) != path or not path.startswith("/") or path.startswith("//") or path == "/":
            raise ValueError("not a path: %r" % (path,))
    return policy


def _machine() -> str:
    machine = platform.machine()
    if not sys.platform.startswith("linux") or machine not in ARCHES or sys.byteorder != "little":
        raise OSError("commands cannot be cut off from the network on this system (%s, %s)" % (sys.platform, machine))
    return machine


def _tasks(pid: int) -> list[int]:
    """The threads of a process. programd starts all that it will ever have before the first command (code.py)."""
    return [int(name) for name in os.listdir("/proc/%d/task" % pid)]


def _reached(pid: int) -> bool:
    """Do signals get to this process or thread? Nothing is sent: 0 only asks."""
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    else:
        return True
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    tkill = _SIGNALS[_machine()][0][1]
    return libc.syscall(ctypes.c_long(tkill), ctypes.c_int(pid), ctypes.c_int(0)) == 0 or ctypes.get_errno() != _EPERM


def install(policy: dict, guard: tuple[int, ...] = ()) -> None:
    """Cut this process off. Raises OSError when that did not work."""
    groups = {os.getpgid(pid) for pid in guard}
    tasks = tuple(sorted({task for pid in guard for task in _tasks(pid)}))
    program = b"".join(struct.pack("=HBBI", *step) for step in build_filter(_machine(), tuple({*guard, *groups}), tasks))
    buffer = ctypes.create_string_buffer(program, len(program))
    fprog = _Fprog(len(program) // 8, ctypes.cast(buffer, ctypes.c_void_p))
    if _prctl(_PR_SET_NO_NEW_PRIVS, 1) != 0:
        raise OSError(ctypes.get_errno(), "no_new_privs could not be set")
    everyone = tuple(dict.fromkeys((*guard, *tasks)))
    _contain(policy, everyone)
    if _prctl(_PR_SET_SECCOMP, _MODE_FILTER, ctypes.addressof(fprog)) != 0:
        raise OSError(ctypes.get_errno(), "the system call filter could not be set")
    verify(policy, everyone)


def verify(policy: dict, guard: tuple[int, ...] = ()) -> None:
    """Does the filter do what it is there for? Asked of the kernel, not of the code above."""
    if _prctl(_PR_GET_NO_NEW_PRIVS) != 1:
        raise OSError("no_new_privs is not set")
    for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            try:
                made = socket.socket(family, kind)
            except OSError as exc:
                if exc.errno != _ENETUNREACH:
                    raise OSError("the system call filter is not in effect") from None
                continue
            made.close()
            raise OSError("a socket could still be made")
    try:
        for end in socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM):
            end.close()
    except PermissionError:
        pass
    else:
        raise OSError("a pair of datagram sockets could still be made")
    if any(_reached(pid) for pid in guard):
        raise OSError("signals still reach the processes that watch over it")
    if _sees_parent():
        raise OSError("other processes are still open to it")
    for folder in ("/dev/shm", policy["home"]):
        if folder in policy["write"]:
            continue
        path = os.path.join(folder, ".cybertron-check-%d" % os.getpid())
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except OSError:
            continue
        os.unlink(path)
        raise OSError("files in %s can still be changed" % ("the home folder" if folder == policy["home"] else folder))
    for path in policy["hide"]:
        if os.path.isfile(path):
            try:
                os.close(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
            except OSError:
                continue
            raise OSError("files with passwords and keys can still be read")


# -- the process that stays ----------------------------------------------------------------------------
def _children() -> list[int]:
    with open("/proc/self/task/%d/children" % os.getpid(), encoding="ascii") as fh:
        return [int(pid) for pid in fh.read().split()]


def supervise(start) -> int:
    """Run ``start`` in a child, and end everything that it leaves behind. Returns the exit code. Raises OSError when
    nothing was started."""
    me, parent = os.getpid(), os.getppid()
    if _prctl(_PR_SET_CHILD_SUBREAPER, 1) != 0 or _prctl(_PR_SET_PDEATHSIG, signal.SIGTERM) != 0:
        raise OSError("what a command leaves behind could not be kept together")
    _children()                         # can they be listed here at all?
    if os.getppid() != parent:          # it ended before the signal for that was set
        raise OSError("the tool daemon has ended")
    watched = {signal.SIGCHLD, signal.SIGTERM, signal.SIGINT, signal.SIGHUP}
    signal.signal(signal.SIGCHLD, lambda *_: None)      # without a handler some systems do not keep it for sigwait()
    before = signal.pthread_sigmask(signal.SIG_BLOCK, watched)
    pid = os.fork()
    if pid == 0:
        code = FAILED
        try:
            os.setsid()                 # "kill 0" then does not mean this process
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)       # Python ignores it, and the command would inherit that
            signal.pthread_sigmask(signal.SIG_SETMASK, before)
            code = start((me, parent))
        finally:
            with contextlib.suppress(Exception):
                sys.stdout.flush()
                sys.stderr.flush()
            os._exit(code)
    try:
        return _wait(pid, watched)
    except BaseException:
        os.kill(me, signal.SIGKILL)
        raise


def _wait(pid: int, watched: set) -> int:
    status: int | None = None

    def reap() -> bool:
        """Is there anything left?"""
        nonlocal status
        while True:
            try:
                ended, how = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return False
            if ended == 0:
                return True
            if ended == pid:
                status = how
    while status is None:
        if signal.sigwait(watched) != signal.SIGCHLD:           # it is to stop
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGTERM)
            end = time.monotonic() + _GRACE_S
            while reap() and status is None and time.monotonic() < end:
                time.sleep(0.01)
            break
        reap()
    while reap():                       # what a killed one had started comes to this process, until there is none
        for child in _children():
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
        time.sleep(0.002)
    code = os.waitstatus_to_exitcode(status) if status is not None else FAILED
    return code if code >= 0 else 128 - code


def _start(policy: dict, command: list[str], guard: tuple[int, ...]) -> int:
    """In the child: cut it off, and become the command. Without one: only say that it worked."""
    try:
        install(policy, guard)
        if not command:
            print(CHECK_OK)
            return 0
        os.execv(command[0], command)
    except Exception as exc:                        # noqa: BLE001 - whatever it is, the command must not run
        print("Not started: %s" % exc, file=sys.stderr)
    return FAILED


def main(argv: list[str]) -> int:
    marker = argv[0][len(MARK):] if argv and argv[0].startswith(MARK) else None
    code = _main(argv if marker is None else argv[1:])
    if marker:                          # only here: whoever ends this process earlier leaves the file behind
        try:
            os.unlink(marker)
        except OSError as exc:
            print("The mark of this command could not be removed: %s" % exc, file=sys.stderr)
    return code


def _main(argv: list[str]) -> int:
    check = argv[1:] == ["--check"]
    if not check and (len(argv) < 3 or argv[1] != "--"):
        print("usage: offline.py POLICY --check | POLICY -- COMMAND [ARG...]", file=sys.stderr)
        return FAILED
    try:
        policy = read_policy(argv[0])
        _machine()
        return supervise(lambda guard: _start(policy, [] if check else argv[2:], guard))
    except Exception as exc:                        # noqa: BLE001 - whatever it is, the command must not run
        print("Not started: %s" % exc, file=sys.stderr)
    return FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
