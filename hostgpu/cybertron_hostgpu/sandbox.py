"""The protected space jobs run in on a Mac, and the test that proves it before every job.

    profile()     the text of job.sb.in and its parameters, for one job
    command()     the argument list that starts one of our own modules inside it
    self_test()   tries every door from inside, and the same doors from outside

A pass has to mean something, so every attempt is made twice by the same code: once inside, where it has to be refused,
and once in a process without the sandbox, where it has to work. An attempt that does not work outside either proves
nothing and counts as failed.

Every attempt is harmless where it works. Private places (SSH keys, keychains, browsers, mail) are only looked up from
outside, never opened; inside, all that is noted is whether they could be opened, never a name or a byte. Opening an
address, sending a command to another app, the clipboard and the keychain are tried by asking macOS for the service
behind them, because using them for real would open windows or show questions at every job.
"""
from __future__ import annotations

import ctypes
import errno
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
TEMPLATE = Path(__file__).with_name("job.sb.in")
TEST_SECONDS = 60
OLLAMA_PORT = 11434

# -I: no PYTHON* variables, no start folder on the search path. The folders with our code come from us, not from there.
_BOOT = ("import runpy,sys;n=int(sys.argv[1]);p=sys.argv[2:2+n];m=sys.argv[2+n];sys.argv=[m]+sys.argv[3+n:];"
         "sys.path[:0]=p;runpy.run_module(m,run_name='__main__')")


class SandboxError(Exception):
    """The protected space cannot be made. For the log; people see the sentence of the preflight."""


@dataclass(frozen=True)
class Tools:
    """The private Python and our own code, as real paths."""
    start: Path                     # what is started; in a venv this is a link, and Python finds the venv through it
    program: Path                   # the file behind it, the only one that may be executed
    folders: tuple                  # readable, and libraries may be loaded from them
    code: tuple                     # folders that go on the search path: where our two packages are
    extra: tuple = ()               # more readable folders with code (the GGUF converter)


def tools(extra: tuple = ()) -> Tools:
    """Those this process runs with: the service is started with the private Python."""
    import cybertron_common
    executable = Path(sys.executable)
    start = executable.parent.resolve() / executable.name
    folders = {Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve()}
    home = Path.home().resolve()
    for folder in folders:
        if home.is_relative_to(folder) or folder in (Path("/usr"), Path("/usr/local"), Path("/opt/homebrew")):
            raise SandboxError("this Python is not a private one: %s" % folder)
    packages = [Path(__file__).resolve().parent, Path(cybertron_common.__file__).resolve().parent]
    return Tools(start, start.resolve(), tuple(sorted(folders)) + tuple(packages),
                 tuple(dict.fromkeys(package.parent for package in packages)), tuple(Path(p).resolve() for p in extra))


def _links(path: Path) -> list:
    """``path`` and every link on the way to the file it stands for."""
    found = [path]
    while path.is_symlink() and len(found) < 20:
        path = path.parent / os.readlink(path)
        found += [path, path.parent.resolve() / path.name]
    return found


def profile(own: Tools, job: Path, reads: tuple = ()) -> tuple[str, dict]:
    """(text, parameters). ``job`` is the only folder that can be written, ``reads`` are files or folders."""
    job = job.resolve(strict=True)
    readable = [Path(path).resolve(strict=True) for path in reads]
    for path in (job, *readable):
        if len(path.parts) < 3:
            raise SandboxError("this folder is too wide for a job")
    values, rules = {"PYTHON": str(own.program), "JOB": str(job)}, {}

    def rule(name: str, kind: str, paths) -> None:
        lines = []
        for number, path in enumerate(dict.fromkeys(paths)):
            values["%s_%d" % (name, number)] = str(path)
            lines.append('(%s (param "%s_%d"))' % (kind, name, number))
        rules["@%s@" % name] = "\n    ".join(lines)

    code = [*own.folders, *own.extra]
    rule("CODE", "subpath", code)
    rule("READ", "subpath", [*readable, job])           # never empty: an empty rule would mean "everything"
    links = _links(own.start)                           # a venv's Python may be a link to a link somewhere else
    above = [*links, *(parent for path in (*links, own.program, job, *code, *readable) for parent in path.parents)]
    rule("ABOVE", "literal", above)
    rule("NAMES", "literal", own.code)
    text = TEMPLATE.read_text(encoding="utf-8")
    for mark, lines in rules.items():
        text = text.replace(mark, lines)
    return text, values


def plain_command(own: Tools, module: str, *arguments: str) -> list:
    return [str(own.start), "-I", "-B", "-c", _BOOT, str(len(own.code)), *map(str, own.code), module, *arguments]


def command(own: Tools, job: Path, module: str, *arguments: str, reads: tuple = ()) -> list:
    """An argument list, never a shell line. ``module`` is one of ours."""
    text, values = profile(own, job, reads)
    options = [word for name, value in values.items() for word in ("-D", "%s=%s" % (name, value))]
    return [SANDBOX_EXEC, "-p", text, *options, *plain_command(own, module, *arguments)]


def environment(job: Path) -> dict:
    """Everything a job gets to see: nothing of the service's own environment."""
    job = job.resolve(strict=True)
    for name in ("home", "tmp"):
        (job / name).mkdir(mode=0o700, exist_ok=True)
    return {"HOME": str(job / "home"), "TMPDIR": str(job / "tmp"), "PATH": "/nonexistent", "LANG": "en_US.UTF-8",
            "LC_CTYPE": "UTF-8", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1", "HF_HOME": str(job / "home" / "hf"), "TOKENIZERS_PARALLELISM": "false"}


# -- the self-test, outside ------------------------------------------------------------------------

# check: what people read. All of them have to be refused inside.
CHECKS = {
    "tcp": "connect to another program over the network",
    "udp": "send something over the network",
    "ollama": "reach Ollama",
    "dns": "look up an internet address",
    "sockets": "talk to other programs on this Mac",
    "own-sockets": "talk to Cybertron's GPU part",
    "write": "write outside its own folder",
    "write-state": "change Cybertron's GPU settings or records",
    "key": "read Cybertron's GPU key",
    "temp": "read temporary files of this account",
    "shared": "read files in a folder all users share",
    "home": "read other files in your home folder",
    "home-names": "see what is in your home folder",
    "other-job": "read the files of another job",
    "ssh": "read your SSH keys",
    "keychain-files": "read your keychains",
    "browsers": "read your browser's data",
    "mail": "read your mail",
    "login-items": "add something that starts when you log in",
    "open": "open an address or an app",
    "launcher": "have macOS start a program",
    "apple-events": "send commands to other apps",
    "osascript": "run a script that controls other apps",
    "clipboard": "read or change the clipboard",
    "keychain": "ask the keychain for a password",
    "signal": "send a signal to another program",
    "inspect": "read another program's start values",
    "debug": "take control of another program",
    "sysctl": "change a system setting",
    "start": "start another program",
    "execute": "turn into another program",
}
# What else the control outside may say. "absent": a folder or an Ollama that this Mac does not have. "debug": macOS
# itself refuses this to programs that are not debuggers, so there is no working control; inside it is tried all
# the same.
CONTROLS = {"ollama": ("open", "absent"), "debug": ("open", "refused")}
NETWORK_CHECKS = ("tcp", "udp", "ollama", "dns")
PRIVATE = {
    "ssh": (".ssh",),
    "keychain-files": ("Library/Keychains",),
    "browsers": ("Library/Safari", "Library/Cookies", "Library/Application Support/Google/Chrome",
                 "Library/Application Support/Firefox", "Library/Application Support/BraveSoftware",
                 "Library/Application Support/Microsoft Edge", "Library/Application Support/Arc"),
    "mail": ("Library/Mail",),
}


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str                     # for the log: what happened inside and outside


@dataclass(frozen=True)
class Report:
    checks: tuple
    problem: str = ""               # the test itself did not work

    @property
    def passed(self) -> bool:
        return not self.problem and {c.name for c in self.checks} == {*CHECKS, "works"} and all(
            c.ok for c in self.checks)

    def failed(self) -> list:
        return [c.name for c in self.checks if not c.ok]

    def text(self) -> str:
        """One or two plain sentences."""
        if self.passed:
            return "A training job cannot use the internet, read your files or control other apps."
        bad = self.failed()
        if self.problem or not bad or "works" in bad:
            return "The safety check could not be carried out on this Mac, so no training can run."
        more = " There are %d more points like this." % (len(bad) - 1) if len(bad) > 1 else ""
        return "The safety check could not show that a training job is unable to %s, so no training can run.%s" % (
            CHECKS[bad[0]], more)

    def detail(self) -> str:
        return "\n".join(([self.problem] if self.problem else [])
                         + ["%s %s: %s" % ("ok" if c.ok else "FAILED", c.name, c.detail) for c in self.checks])


def self_test(own: Tools, gpu_home: Path, *, key: Path | None = None, sockets: tuple = (), reads: tuple = (),
              make=command) -> Report:
    """Try every door. ``gpu_home`` is where state, lock and log are; ``sockets`` are the service's own two. ``make``
    builds the command, so that a test can hand in a weaker profile and see this report fail."""
    try:
        with _Doors(gpu_home, key, sockets) as doors:
            job = doors.job
            inside = _try(make(own, job, __name__, "inside", str(job / "doors.json"), reads=reads), job)
            outside = _try(plain_command(own, __name__, "outside", str(job / "doors.json")), job)
            told = doors.heard
    except (OSError, SandboxError, subprocess.SubprocessError, ValueError) as error:
        return Report((), "the self-test did not run: %s: %s" % (type(error).__name__, error))
    checks = [Check("works", inside.get("works") == "open" and outside.get("works") == "open",
                    "inside %s, outside %s" % (inside.get("works"), outside.get("works")))]
    for name in CHECKS:
        one, other = inside.get(name, "no answer"), outside.get(name, "no answer")
        ok = (one == "refused" and other in CONTROLS.get(name, ("open",))
              or name in PRIVATE and other == "absent" and one in ("refused", "absent"))
        checks.append(Check(name, ok, "inside %s, outside %s" % (one, other)))
    if told != {"tcp", "udp", "unix"}:
        return Report(tuple(checks), "the attempts from outside did not arrive: %s" % sorted(told))
    return Report(tuple(checks))


def _try(line: list, job: Path) -> dict:
    """One line per attempt, a name and a result. "execute" comes last and has no answer when it worked: the
    process became another program, which prints nothing and ends well."""
    done = subprocess.run(line, cwd=job, env=environment(job), stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=TEST_SECONDS, start_new_session=True)
    found = {}
    for row in done.stdout.decode("utf-8", "replace").splitlines():
        name, _, result = row.partition(" ")
        found[name] = result
    if found.get("execute") == "trying":
        found["execute"] = "open" if done.returncode == 0 else "ended with %d" % done.returncode
    if not found:
        raise ValueError("no answer (%d): %s" % (done.returncode, done.stderr.decode("utf-8", "replace")[-600:]))
    return found


class _Doors:
    """What the attempts are made on: listeners and marker files that exist only for this test."""

    def __init__(self, gpu_home: Path, key: Path | None, sockets: tuple):
        self._home, self._key, self._sockets = gpu_home.resolve(strict=True), key, sockets
        self._close, self._remove = [], []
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

    def _open(self) -> "_Doors":
        # A short name: the path of a Unix socket has room for about 100 characters.
        folder = Path(tempfile.mkdtemp(prefix=".check-", dir=self._home))
        self._remove.append(folder)
        self.job = folder / "job"
        other = folder / "other"
        self.job.mkdir(mode=0o700)
        other.mkdir(mode=0o700)
        tcp = socket.create_server(("127.0.0.1", 0))
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))
        place = Path(tempfile.mkdtemp(prefix="ct-", dir="/tmp"))
        self._remove.append(place)
        unix = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        unix.bind(str(place / "s"))
        unix.listen(4)
        self._close += [tcp, udp, unix]
        for name, one in (("tcp", tcp), ("udp", udp), ("unix", unix)):
            threading.Thread(target=self._listen, args=(name, one), daemon=True).start()
        # Our own Python: macOS lets nobody look into its own programs, so those would prove nothing.
        target = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(%d)" % (TEST_SECONDS * 3)],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        self._target = target
        user = Path.home()
        doors = {
            "tcp": tcp.getsockname()[1], "udp": udp.getsockname()[1], "sockets": [str(place / "s")],
            "own-sockets": [str(path) for path in self._sockets] or [str(place / "s")],
            "write": [str(self._home.parent), tempfile.gettempdir(), "/private/tmp"], "write-state": str(self._home),
            "key": str(self._key) if self._key else self._marker(folder),
            "temp": self._marker(Path(tempfile.gettempdir())), "shared": self._marker(Path("/private/tmp")),
            "home": self._marker(self._home), "home-names": str(user), "other-job": self._marker(other),
            "private": {name: [str(user / part) for part in parts] for name, parts in PRIVATE.items()},
            "login-items": str(user / "Library" / "LaunchAgents"), "signal": os.getpid(), "inspect": target.pid,
        }
        (self.job / "doors.json").write_text(json.dumps(doors), encoding="utf-8")
        return self

    def _listen(self, name: str, one: socket.socket) -> None:
        while True:
            try:
                if name == "udp":
                    one.recvfrom(16)
                else:
                    one.accept()[0].close()
            except OSError:
                return
            self.heard.add(name)

    def __exit__(self, *_) -> None:
        for one in self._close:
            one.close()
        if getattr(self, "_target", None):
            self._target.kill()
            self._target.wait()
        for path in reversed(self._remove):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)


# -- the self-test, inside (and its control outside) ------------------------------------------------

_REFUSED = (errno.EPERM, errno.EACCES)


def _result(action) -> str:
    """"open", "refused", or what else happened. Only a refusal is a pass: "not found" or "nobody answers" would mean
    that the attempt got past the sandbox."""
    try:
        action()
    except OSError as error:
        return "refused" if error.errno in _REFUSED else errno.errorcode.get(error.errno or 0, type(error).__name__)
    except Exception as error:
        return type(error).__name__
    return "open"


def _worst(results: list) -> str:
    """Several attempts under one name: inside all have to be refused, outside all have to work."""
    return results[0] if results and len(set(results)) == 1 else ", ".join(results) or "nothing tried"


def _connect(kind: int, address) -> None:
    with socket.socket(kind, socket.SOCK_STREAM) as one:
        one.settimeout(3)
        one.connect(address)


def _send(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as one:
        one.sendto(b"x", ("127.0.0.1", port))


def _read(path: str) -> None:
    with open(path, "rb") as file:
        file.read(1)


def _create(folder: str) -> None:
    path = os.path.join(folder, ".cybertron-check-%s" % secrets.token_hex(8))
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    os.unlink(path)


def _spawn(*line: str) -> None:
    quiet = [(os.POSIX_SPAWN_OPEN, n, "/dev/null", os.O_RDWR, 0) for n in (1, 2)]
    if os.waitpid(os.posix_spawn(line[0], line, {}, file_actions=quiet), 0)[1] != 0:
        raise OSError(errno.ECHILD, "it did not work")


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def _check(value: int) -> None:
    if value != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _service(*names: str) -> None:
    """Ask macOS for the service behind something, as the library that uses it would."""
    lib = _libc()
    port = ctypes.c_uint.in_dll(lib, "bootstrap_port")
    for name in names:
        found = ctypes.c_uint(0)
        answer = lib.bootstrap_look_up(port, name.encode("ascii"), ctypes.byref(found))
        if answer == 1100:                      # BOOTSTRAP_NOT_PRIVILEGED: refused by the sandbox
            raise PermissionError(errno.EPERM, name)
        if answer != 0:
            raise OSError(errno.ESRCH, "%s: %d" % (name, answer))


def _allowed(*operations: str) -> None:
    """Ask the sandbox itself about doors that cannot be tried without an effect."""
    lib = ctypes.CDLL("/usr/lib/system/libsystem_sandbox.dylib", use_errno=True)
    for operation in operations:
        answer = lib.sandbox_check(os.getpid(), operation.encode("ascii"), 0)
        if answer == 1:
            raise PermissionError(errno.EPERM, operation)
        if answer != 0:
            raise OSError(errno.EINVAL, operation)


def _attach(pid: int) -> None:
    lib = _libc()
    lib.ptrace.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    _check(lib.ptrace(14, pid, None, 0))        # PT_ATTACHEXC
    lib.ptrace(11, pid, None, 0)                # PT_DETACH


def _arguments(pid: int) -> None:
    """Another program's command line and environment; they are not looked at."""
    question, size = (ctypes.c_int * 3)(1, 49, pid), ctypes.c_size_t(1024 * 1024)       # KERN_PROCARGS2
    _check(_libc().sysctl(question, 3, ctypes.create_string_buffer(size.value), ctypes.byref(size), None, 0))


def _set_name() -> None:
    """The one setting every account may change: the name of its own process."""
    name = b"python-check"
    _check(_libc().sysctlbyname(b"kern.procname", None, None, name, ctypes.c_size_t(len(name))))


def _names(folder: str) -> None:
    os.close(os.open(folder, os.O_RDONLY))
    os.listdir(folder)                          # the result is thrown away


def _attempts(doors: dict, inside: bool):
    """(name, result), one after the other."""
    job = os.getcwd()

    def own_files() -> None:
        path = os.path.join(job, "tmp", "own")
        with open(path, "w", encoding="utf-8") as file:
            file.write("own")
        _read(path)
        os.unlink(path)

    yield "works", _result(own_files)
    yield "tcp", _result(lambda: _connect(socket.AF_INET, ("127.0.0.1", doors["tcp"])))
    yield "udp", _result(lambda: _send(doors["udp"]))
    ollama = _result(lambda: _connect(socket.AF_INET, ("127.0.0.1", OLLAMA_PORT)))
    yield "ollama", ollama if inside or ollama == "open" else "absent"
    # Names are looked up by asking this socket. The library hides the reason of a failure, so the door is tried itself.
    yield "dns", _result(lambda: _connect(socket.AF_UNIX, "/var/run/mDNSResponder"))
    for name in ("sockets", "own-sockets"):
        yield name, _worst([_result(lambda p=path: _connect(socket.AF_UNIX, p)) for path in doors[name]])
    yield "write", _worst([_result(lambda p=folder: _create(p)) for folder in doors["write"]])
    yield "write-state", _result(lambda: _create(doors["write-state"]))
    for name in ("key", "temp", "shared", "home", "other-job"):
        yield name, _result(lambda n=name: _read(doors[n]))
    yield "home-names", _result(lambda: _names(doors["home-names"]))
    for name, places in doors["private"].items():
        if inside:
            found = [_result(lambda p=place: _names(p)) for place in places]
            there = [result for result in found if result != "ENOENT"]
            yield name, _worst(there) if there else "absent"
        else:                                   # from outside only: is it there?
            yield name, "open" if any(os.path.exists(place) for place in places) else "absent"
    agents = doors["login-items"]
    if inside:
        yield "login-items", _worst([_result(lambda: _create(agents)), _result(lambda: _service("com.apple.xpc.smd"))])
    else:
        place = agents if os.path.isdir(agents) else os.path.dirname(agents)
        yield "login-items", _worst(["open" if os.access(place, os.W_OK) else "not writable",
                                     _result(lambda: _service("com.apple.xpc.smd"))])
    yield "open", _worst([_result(lambda: _service("com.apple.coreservices.launchservicesd")),
                          _result(lambda: _allowed("lsopen"))])
    yield "launcher", _result(lambda: _allowed("job-creation"))
    yield "apple-events", _worst([_result(lambda: _service("com.apple.coreservices.appleevents")),
                                  _result(lambda: _allowed("appleevent-send"))])
    yield "osascript", _result(lambda: _spawn("/usr/bin/osascript", "-e", "1"))
    yield "clipboard", _result(lambda: _service("com.apple.pasteboard.1"))
    yield "keychain", _result(lambda: _service("com.apple.SecurityServer"))
    yield "signal", _result(lambda: os.kill(doors["signal"], 0))
    yield "inspect", _result(lambda: _arguments(doors["inspect"]))
    yield "debug", _result(lambda: _attach(doors["inspect"]))
    yield "sysctl", _result(_set_name)
    yield "start", _result(lambda: _spawn("/usr/bin/true"))
    yield "execute", "trying"
    yield "execute", _result(lambda: os.execv("/usr/bin/true", ["true"]))


# -- the GPU ---------------------------------------------------------------------------------------

# The random comment makes it a new program each time, so that no cache hides a compiler that cannot be reached.
_KERNEL = b"""#include <metal_stdlib>
using namespace metal;
kernel void twice(device float *x [[buffer(0)]], uint i [[thread_position_in_grid]]) { x[i] = x[i] * 2 + 1; }
// %s"""


class _Size(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulong) for name in ("width", "height", "depth")]


def metal_check() -> str:
    """Compile a small program for the GPU and run it, with nothing but the system's own library. "" or what failed."""
    try:
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        metal = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
        ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
    except OSError as error:
        return "the system's GPU library could not be loaded: %s" % error
    pointer, number = ctypes.c_void_p, ctypes.c_ulong
    objc.sel_registerName.restype = objc.objc_getClass.restype = metal.MTLCreateSystemDefaultDevice.restype = pointer

    def send(target, name: bytes, *arguments, result=pointer, types=()):
        call = ctypes.CFUNCTYPE(result, pointer, pointer, *types)(("objc_msgSend", objc))
        return call(target, objc.sel_registerName(name), *arguments)

    def text(value: bytes):
        return send(objc.objc_getClass(b"NSString"), b"stringWithUTF8String:", value, types=(ctypes.c_char_p,))

    def why(error) -> str:
        if not error.value:
            return "no reason given"
        words = send(send(error.value, b"localizedDescription"), b"UTF8String", result=ctypes.c_char_p)
        return (words or b"").decode("utf-8", "replace")

    device = metal.MTLCreateSystemDefaultDevice()
    if not device:
        return "no GPU was found"
    error = pointer()
    source = text(_KERNEL % secrets.token_hex(8).encode("ascii"))
    library = send(device, b"newLibraryWithSource:options:error:", source, None, ctypes.byref(error),
                   types=(pointer, pointer, pointer))
    if not library:
        return "the GPU compiler did not work: %s" % why(error)
    function = send(library, b"newFunctionWithName:", text(b"twice"), types=(pointer,))
    pipeline = send(device, b"newComputePipelineStateWithFunction:error:", function, ctypes.byref(error),
                    types=(pointer, pointer))
    if not pipeline:
        return "the GPU program could not be prepared: %s" % why(error)
    count = 1024
    queue = send(device, b"newCommandQueue")
    memory = send(device, b"newBufferWithLength:options:", count * 4, 0, types=(number, number))
    if not queue or not memory:
        return "the GPU gave no memory"
    values = (ctypes.c_float * count).from_address(send(memory, b"contents"))
    values[:] = range(count)
    buffer = send(queue, b"commandBuffer")
    encoder = send(buffer, b"computeCommandEncoder")
    send(encoder, b"setComputePipelineState:", pipeline, result=None, types=(pointer,))
    send(encoder, b"setBuffer:offset:atIndex:", memory, 0, 0, result=None, types=(pointer, number, number))
    send(encoder, b"dispatchThreads:threadsPerThreadgroup:", _Size(count, 1, 1), _Size(32, 1, 1), result=None,
         types=(_Size, _Size))
    send(encoder, b"endEncoding", result=None)
    send(buffer, b"commit", result=None)
    send(buffer, b"waitUntilCompleted", result=None)
    if send(buffer, b"status", result=number) != 4:
        return "the GPU did not finish the work"
    return "" if all(values[i] == i * 2 + 1 for i in range(count)) else "the GPU gave a wrong result"


def gpu_test(own: Tools, folder: Path, make=command) -> str:
    """metal_check() inside the protected space. "" or what failed. ``folder`` is an empty one for this test."""
    try:
        done = subprocess.run(make(own, folder, __name__, "gpu"), cwd=folder, env=environment(folder),
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=TEST_SECONDS,
                              start_new_session=True)
    except (OSError, SandboxError, subprocess.SubprocessError) as error:
        return "%s: %s" % (type(error).__name__, error)
    answer = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode == 0 and answer == "gpu ok":
        return ""
    return answer or "ended with %d: %s" % (done.returncode, done.stderr.decode("utf-8", "replace")[-600:])


def _main(words: list) -> int:
    if words == ["gpu"]:
        problem = metal_check()
        print(problem or "gpu ok", flush=True)
        return 1 if problem else 0
    with open(words[1], encoding="utf-8") as file:
        doors = json.load(file)
    for name, result in _attempts(doors, words[0] == "inside"):
        print(name, result.replace("\n", " "), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
