"""Run one command without any network (the Code tab, SPEC "Deviations", Code tab).

    python3 -I -S offline.py -- /bin/bash -lc "make test"
    python3 -I -S offline.py --check            prints "offline-ok"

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
  that it could write into the input of a process with network, such as an MCP server. Files are not restricted by it.
* System calls of another architecture (32-bit code) fail, so the numbers below cannot be gone around.
* ``no_new_privs`` is set, which the filter needs. ``sudo`` and other setuid programs then do nothing.

The price: a test that opens a port on localhost fails as well. The agent then asks to run it with the network,
which is an approval card.

The filter is checked from inside before the command starts. If anything is not as expected, the command
does not run. Nothing but the standard library: this file is started on its own."""

from __future__ import annotations

import ctypes
import os
import platform
import socket
import struct
import sys

FAILED = 125                    # exit code when the command was not started because the filter is not in place
CHECK_OK = "offline-ok"

_PR_SET_NO_NEW_PRIVS, _PR_GET_NO_NEW_PRIVS, _PR_SET_SECCOMP, _MODE_FILTER = 38, 39, 22, 2
_LD_ABS, _JEQ, _JGE, _AND, _RET = 0x20, 0x15, 0x35, 0x54, 0x06
_ALLOW, _ERRNO = 0x7FFF0000, 0x00050000
_EPERM, _ENOSYS, _ENETUNREACH = 1, 38, 101          # Linux numbers
_AF_NETLINK = 16
_NR, _ARCH, _ARG0, _ARG1 = 0, 4, 16, 24    # offsets in struct seccomp_data (little endian: the low half comes first)

# machine -> (audit architecture, socket(), socketpair(), calls that are refused)
ARCHES = {
    "x86_64": (0xC000003E, 41, 53, (101, 311, 438)),    # ptrace, process_vm_writev, pidfd_getfd
    "aarch64": (0xC00000B7, 198, 199, (117, 271, 438)),
}
_LANDLOCK_CREATE, _LANDLOCK_ADD, _LANDLOCK_RESTRICT = 444, 445, 446     # the same everywhere
_LANDLOCK_REFER = 1 << 13       # moving files between folders, which a landlocked process needs a rule for
IO_URING_SETUP = 425            # the same everywhere
X32_BIT = 0x40000000


def build_filter(machine: str) -> list[tuple[int, int, int, int]]:
    """The program as (code, jump if true, jump if false, k)."""
    arch, sock, pair, refused = ARCHES[machine]
    deny = lambda errno: (_RET, 0, 0, _ERRNO | errno)       # noqa: E731
    out = [(_LD_ABS, 0, 0, _ARCH), (_JEQ, 1, 0, arch), deny(_EPERM), (_LD_ABS, 0, 0, _NR)]
    if machine == "x86_64":
        out += [(_JGE, 0, 1, X32_BIT), deny(_EPERM)]
    for number in refused:
        out += [(_JEQ, 0, 1, number), deny(_EPERM)]
    out += [(_JEQ, 0, 1, IO_URING_SETUP), deny(_ENOSYS)]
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


def _contain() -> None:
    """Enter a Landlock domain: no looking into, or writing to, processes outside it. Raises OSError."""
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
    if version < 2:
        raise OSError("other processes could not be shut off (the kernel is too old)")
    attr = ctypes.create_string_buffer(struct.pack("=Q", _LANDLOCK_REFER), 8)
    rules = call("create", _LANDLOCK_CREATE, attr, ctypes.c_size_t(8), ctypes.c_uint(0))
    root = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        rule = ctypes.create_string_buffer(struct.pack("=Qi", _LANDLOCK_REFER, root), 12)
        call("rule", _LANDLOCK_ADD, ctypes.c_int(rules), ctypes.c_int(1), rule, ctypes.c_uint(0))
        call("restrict", _LANDLOCK_RESTRICT, ctypes.c_int(rules), ctypes.c_uint(0))
    finally:
        os.close(root)
        os.close(rules)


def install() -> None:
    """Cut this process off. Raises OSError when that did not work."""
    machine = platform.machine()
    if not sys.platform.startswith("linux") or machine not in ARCHES or sys.byteorder != "little":
        raise OSError("commands cannot be cut off from the network on this system (%s, %s)" % (sys.platform, machine))
    program = b"".join(struct.pack("=HBBI", *step) for step in build_filter(machine))
    buffer = ctypes.create_string_buffer(program, len(program))
    fprog = _Fprog(len(program) // 8, ctypes.cast(buffer, ctypes.c_void_p))
    if _prctl(_PR_SET_NO_NEW_PRIVS, 1) != 0:
        raise OSError(ctypes.get_errno(), "no_new_privs could not be set")
    _contain()
    if _prctl(_PR_SET_SECCOMP, _MODE_FILTER, ctypes.addressof(fprog)) != 0:
        raise OSError(ctypes.get_errno(), "the system call filter could not be set")
    verify()


def verify() -> None:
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
    if _sees_parent():
        raise OSError("other processes are still open to it")


def main(argv: list[str]) -> int:
    check = argv == ["--check"]
    if not check and (len(argv) < 2 or argv[0] != "--"):
        print("usage: offline.py --check | -- COMMAND [ARG...]", file=sys.stderr)
        return FAILED
    try:
        install()
        if check:
            print(CHECK_OK)
            return 0
        os.execv(argv[1], argv[1:])
    except Exception as exc:                        # noqa: BLE001 - whatever it is, the command must not run
        print("Not started: %s" % exc, file=sys.stderr)
    return FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
