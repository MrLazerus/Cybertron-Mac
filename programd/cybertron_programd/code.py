"""What the coding agent of the Code tab does in the program's home: ``POST /v1/code``.

    {"op": "...", "call_id": "...", "args": {...}} -> {"ok", "text", "meta", "changes"}

The agent itself is in the control server (``server/cybertron/code_agent.py``), which decides what may run
and asks the user. Here are the hands: files below the home folder, searching, and commands. A command runs
without any network (``offline.py``) unless the server says ``network: true``, which it does only after an
approval. When the network cannot be cut off, a command without that is refused, not run anyway. Without network
it can change files only in the project folder, in a temporary folder and in a cache of its own, and cannot read
passwords and keys; ``wide`` and ``private`` lift one of these each, again only after an approval.

No command is given the secrets of the program's resources, and one without network cannot read the files they are in. One with
network is not in the sandbox and could open them like any other program of this user. It starts from a clean shell, so that what an
earlier command left in start files, in ``~/bin`` or in the hooks of a repository does not run in it (code_guard.py). And
nothing of a command without network is still running by then: offline.py ends all of it. Commands run one after the
other, and what an earlier one has changed is looked at, and has to be known to the user, right before one with network.

``changes`` is what the call did to text files: ``{"path", "before", "after"}``, with None for a file that
was not there. ``path`` is relative to the home folder."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import json
import os
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from cybertron_common.code_paths import PRIVATE, private

from .code_files import HomeFiles
from .code_guard import Report, Watch, addresses, git_settings
from .config import Config
from .files import PathOutsideHome, confine_to_home, list_entries
from .offline import CHECK_OK, MARK
from .result import ToolError, ToolResult, fail
from .shell import ShellManager, _kill_group, terminate_group, wait_exit

OFFLINE = Path(__file__).with_name("offline.py")
SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "target",
    "dist", "build", ".next", ".cache", ".cybertron", ".gradle", ".idea"})
MAX_RESULTS = 200               # paths or lines in the answer to one search
MAX_WALK = 20000                # files looked at by one search
MAX_LINE = 400
SEARCH_SECONDS = 30
TEXT_CAP = 48 * 1024            # of one answer; the server cuts again
DIFF_FILE_BYTES = 256 * 1024    # a bigger file is listed as changed, without its text
DIFF_TOTAL_BYTES = 8 * 1024 * 1024
DIFF_FILES = 3000               # a folder with more files is not watched while a command runs
MAX_CHANGES = 100
REPLY_TEXT_CHARS = 1_200_000    # of all the texts in one answer: the server reads at most 16 MB of it
CANCEL_WAIT_S = 4               # for a command that is just being started
EARLY_CANCELS = 100             # remembered, for calls that have not arrived yet

MAX_LATER = 200                 # files that run later, named in one answer
LATER_BYTES = 9000              # and of their names and versions: the server takes only a small "meta"
SAVE_BYTES = 2 * 1024 * 1024    # of a file the user saves in the editor
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Variables that make a shell, git or the loader of programs run something else first.
_STEER = ("BASH_ENV", "ENV", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "IFS", "CDPATH", "NODE_OPTIONS", "PERL5OPT", "PERL5LIB", "RUBYOPT",
          "RUBYLIB")
_STEER_FAMILY = ("BASH_FUNC_", "GIT_", "LD_", "PYTHON")

STOPPED = "Stopped before it was run."
OFFLINE_END_S = 8               # for a stopped command without network; offline.py goes on after that if it has to
LEFT_WAIT_S = 3
THREADS = 16                    # of programd, from the first command on
MARKER = "code-offline-"        # a file in the run folder: something may be left of a command. gridctl removes it after a stop
LEFT_OVER = ("Not run: an earlier command without network could not be ended completely, and what is left of it could act through this one. "
             "Ask the user to stop this program and start it again.")
TOO_MANY = ("Not run: there are too many files in the home folder to check whether an earlier command left something that would run with network. "
            "Remove folders that are not needed, such as build output, and try again.")
NOT_SEEN = ("Not run: it could not be checked completely whether an earlier command left something in the home folder that would run with network. "
            "This is in the way: %s. Tell the user, or remove it if it is not needed.")
IN_RUN_DIR = "Not run: this command could change the files by which Cybertron notices what is left of a command."
CHANGED = "Not run: files changed that are run or read by other tools later, and the user has not seen that yet."


class _TooMuch(Exception):
    """A walk over folders that was given up: too many, too slow, or stopped."""


class CodeShell(ShellManager):
    """Its own shell, so that the folder the chat works in does not move."""

    def __init__(self, cfg: Config, offline: bool):
        super().__init__(cfg)
        self.offline = offline
        self.kill_at_close = not offline
        self.policy: dict = {}              # these three are set just before each command
        self.more_env: dict[str, str] = {}
        self.marker = ""
        self.going: dict[str, asyncio.subprocess.Process] = {}      # marker -> its offline.py, until that has ended

    def _argv(self, script: str) -> list[str]:
        if not self.offline:
            return [self.bash, "--noprofile", "--norc", "-c", script]
        # -I -S: nothing in the program's home can get into the helper before the filter is in place.
        return [sys.executable, "-I", "-S", str(OFFLINE), MARK + self.marker, json.dumps(self.policy), "--", *super()._argv(script)]

    def _began(self, proc: asyncio.subprocess.Process) -> None:
        if self.offline:
            self.going[self.marker] = proc

    async def _terminate(self, proc: asyncio.subprocess.Process, pgid: int) -> None:
        if not self.offline:
            await terminate_group(proc, pgid)
            return
        _kill_group(pgid, signal.SIGTERM)       # never SIGKILL: offline.py has to end what the command has started
        await wait_exit(proc, OFFLINE_END_S)

    def _env(self, with_secrets: bool = False) -> dict[str, str]:
        env = {k: v for k, v in super()._env(False).items() if k not in _STEER and not k.startswith(_STEER_FAMILY)}
        env["GIT_PAGER"] = "cat"
        if not self.offline:
            env["PATH"] = SYSTEM_PATH
        env.update(self.more_env)
        return env


def _still_ending() -> bool:
    """Is an offline.py of this program at work, perhaps one that an earlier programd has started, from another folder? Those of
    other programs are usually not to be seen at all (ProtectProc=), and do not count where they are."""
    for name in os.listdir("/proc") if sys.platform.startswith("linux") else ():
        if name.isdigit():
            with contextlib.suppress(FileNotFoundError, ProcessLookupError, PermissionError):       # ended, or of somebody else
                with open(f"/proc/{name}/status", "rb") as fh:
                    uid = next((line.split()[1] for line in fh.read(16384).splitlines() if line.startswith(b"Uid:")), b"")
                if uid != b"%d" % os.getuid():          # the first number: the real one
                    continue
                with open(f"/proc/{name}/cmdline", "rb") as fh:
                    if any(word.startswith(MARK.encode()) for word in fh.read(16384).split(b"\x00")[1:8]):
                        return True
    return False


class CodeTools:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.instance = secrets.token_hex(8)    # the server notices by it that what is known here is from a new start
        self.home = Path(os.path.realpath(cfg.home))
        self._online = CodeShell(cfg, offline=False)
        self._offline = CodeShell(cfg, offline=True)
        self.watch = Watch(self.home)
        self.watch.env = {**self._online._env(), "HOME": str(self.home)}
        self._temp = ""
        self._one = asyncio.Lock()          # commands run one after the other
        self._pool: ThreadPoolExecutor | None = None
        self._starting = asyncio.Lock()
        self._writing = threading.Lock()
        self._searches: dict[str, asyncio.subprocess.Process] = {}
        self._can_cut: bool | None = None
        self._live: dict[str, threading.Event] = {}     # calls under way; set = it has to stop
        self._early: dict[str, None] = {}               # cancelled before they arrived
        self._ran: set[str] = set()                     # calls whose command was started, or perhaps was

    async def run(self, call_id: str, op: str, args: Any) -> dict:
        args = args if isinstance(args, dict) else {}
        handler = getattr(self, "_op_" + op, None) if isinstance(op, str) and op.isidentifier() else None
        changes: list[dict] = []
        stop = self._live[call_id] = threading.Event()
        try:
            if call_id in self._early:
                del self._early[call_id]
                raise ToolError(STOPPED)
            if handler is None:
                raise ToolError(f"unknown operation {op!r}")
            result = await handler(call_id, args, changes)
        except (ToolError, PathOutsideHome) as exc:
            result = fail(str(exc))
        except OSError as exc:
            result = fail(f"{exc.filename or 'file'}: {exc.strerror or exc}")
        except (TypeError, ValueError, OverflowError) as exc:
            result = fail(f"These arguments do not work: {exc}")
        finally:
            if self._live.get(call_id) is stop:
                del self._live[call_id]
            ran = call_id in self._ran
            self._ran.discard(call_id)
        if op == "exec" and not ran:
            result.meta["ran"] = False          # refused or stopped before it: for the server's audit log
        wire = result.to_wire()
        room = REPLY_TEXT_CHARS
        for change in changes[:MAX_CHANGES]:
            size = len(change["before"] or "") + len(change["after"] or "")
            if size > room:
                change["before"] = change["after"] = None       # listed as changed, without its text
            else:
                room -= size
        return {"ok": wire["ok"], "text": wire["text"], "meta": wire["meta"], "changes": changes[:MAX_CHANGES]}

    async def cancel(self, call_id: str) -> bool:
        """Also for a call that has not started its command yet: it then never does."""
        stop = self._live.get(call_id)
        if stop is None:
            if call_id.startswith("code-"):         # it may have overtaken its call; the ids are used only once
                self._early[call_id] = None
                while len(self._early) > EARLY_CANCELS:
                    del self._early[next(iter(self._early))]
            return False
        stop.set()
        end = time.monotonic() + CANCEL_WAIT_S
        while self._live.get(call_id) is stop and time.monotonic() < end:
            for shell in (self._online, self._offline):
                if await shell.cancel(call_id):
                    return True
            search = self._searches.get(call_id)
            if search is not None:
                await terminate_group(search, search.pid)
                return True
            await asyncio.sleep(0.02)
        return True

    async def close(self) -> None:
        await asyncio.gather(*(self.cancel(call_id) for call_id in list(self._live)), return_exceptions=True)
        await self._online.close()
        await self._offline.close()
        if self._temp:
            await asyncio.to_thread(shutil.rmtree, self._temp, True)

    # -- paths -------------------------------------------------------------------------------------
    def _path(self, args: dict, key: str = "path", default: str | None = None) -> Path:
        """Relative to ``folder``, and never outside the home folder."""
        raw = args.get(key)
        folder = self._folder(args)
        if raw in (None, ""):
            if default is None:
                raise ToolError(f"{key} is required")
            raw = default
        if not isinstance(raw, str):
            raise ToolError(f"{key} must be a string")
        if not raw.startswith(("/", "~")):
            raw = str(folder / raw)
        path = confine_to_home(self.home, raw)
        expected = args.get("expected")         # where it was when the rules, and perhaps the user, were asked
        if isinstance(expected, str) and expected != self.rel(path).encode("utf-16", "surrogatepass").decode("utf-16", "replace"):
            raise ToolError(f"{raw} leads somewhere else now than when this was checked, so nothing was done. Look again.")
        return path

    def _folder(self, args: dict) -> Path:
        raw = args.get("folder")
        return confine_to_home(self.home, raw if isinstance(raw, str) else "")

    def _hidden(self, path: Path, args: dict) -> bool:
        """Files with passwords and keys, unless the user has approved this search of them. And the user's rules about
        reading, for searches that come across many files: pairs of pattern and "is it refused", the last one that
        matches counts. The same as code_rules.py in the server."""
        if args.get("private") is not True and private(self.rel(path)):
            return True
        rules = args.get("read_rules")
        if not isinstance(rules, list) or not rules:
            return False
        forms = (self.rel(path), os.path.relpath(path, self._folder(args)))
        refused = False
        for rule in rules:
            if isinstance(rule, list) and len(rule) == 2 and any(fnmatch.fnmatchcase(f, str(rule[0])) for f in forms):
                refused = rule[1] is True
        return refused

    def rel(self, path: Path) -> str:
        return os.path.relpath(path, self.home)

    def _text(self, path: Path) -> str | None:
        """The text of a small text file; None when there is none, or it is no such file."""
        try:
            # Never through a link: what a command put in the place of a file may point out of the home folder.
            with os.fdopen(self._files()._open(path), "rb") as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size > DIFF_FILE_BYTES:
                    return None
                data = fh.read(DIFF_FILE_BYTES + 1)
        except OSError:
            return None
        if b"\x00" in data or len(data) > DIFF_FILE_BYTES:
            return None
        return data.decode("utf-8", "replace")

    def _files(self) -> HomeFiles:
        return HomeFiles(self.cfg, self.home)

    # -- operations --------------------------------------------------------------------------------
    async def _op_probe(self, call_id: str, args: dict, changes: list) -> ToolResult:
        """Can a command be cut off from the network here? Tried, not guessed."""
        await self._all_threads()
        if not self._can_cut:
            self._can_cut, detail = False, ""
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-S", str(OFFLINE), MARK, json.dumps(self._policy({})), "--check", stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                out, err = await asyncio.wait_for(proc.communicate(), 20)
                self._can_cut = proc.returncode == 0 and out.decode("ascii", "replace").strip() == CHECK_OK
                detail = err.decode("utf-8", "replace").strip()[:300]
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                detail = "the check did not answer"
            return ToolResult(ok=True, text=detail, meta={"offline": self._can_cut})
        return ToolResult(ok=True, text="", meta={"offline": True})

    async def _all_threads(self) -> None:
        """Start every thread that programd will have. offline.py keeps signals away from each of them by its number, so none
        may come later."""
        async with self._starting:
            if self._pool is None:
                pool = ThreadPoolExecutor(THREADS, "programd")
                together = threading.Barrier(THREADS)           # so that each of them gets one, and none gets two
                await asyncio.gather(*(asyncio.wrap_future(pool.submit(together.wait, 20)) for _ in range(THREADS)))
                asyncio.get_running_loop().set_default_executor(pool)
                self._pool = pool

    # -- what is left of commands without network ----------------------------------------------------
    def _new_marker(self) -> str:
        path = self.cfg.socket_path.parent / (MARKER + secrets.token_hex(8))
        path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        return str(path)

    def _settle(self) -> None:
        """Forget those that have ended. offline.py has removed the marker itself, unless it was stopped (SIGTERM) before it
        had started anything. In every other case the marker stays, and with it the refusal."""
        for marker, proc in list(self._offline.going.items()):
            if proc.returncode is not None:
                del self._offline.going[marker]
                if proc.returncode == -signal.SIGTERM:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(marker)

    def _something_left(self) -> bool:
        """Also of a command that an earlier programd has started."""
        try:
            names = os.listdir(self.cfg.socket_path.parent)
        except FileNotFoundError:
            names = []
        return any(name.startswith(MARKER) for name in names) or _still_ending()

    async def _nothing_left(self, stop: threading.Event | None) -> None:
        """Wait for it, for a moment. Raises ToolError when something may be left."""
        end = time.monotonic() + LEFT_WAIT_S
        while True:
            self._settle()
            if not self._offline.going and not await asyncio.to_thread(self._something_left):
                return
            if stop is not None and stop.is_set():
                raise ToolError(STOPPED)
            if time.monotonic() > end:
                raise ToolError(LEFT_OVER)
            await asyncio.sleep(0.2)

    # -- where a command may write -------------------------------------------------------------------
    def _places(self) -> dict[str, str]:
        """A temporary folder and a cache that only commands without network use. Not the caches of everybody: what is
        in those is run by later commands with network."""
        if not self._temp or not os.path.isdir(self._temp):
            self._temp = os.path.realpath(tempfile.mkdtemp(prefix="cybertron-code-"))
            self.watch.more = [self._temp]
        places = {"TMPDIR": self._temp, "TMP": self._temp, "TEMP": self._temp}
        cache = self.home / ".cache" / "cybertron-code"
        with contextlib.suppress(OSError):
            cache.mkdir(parents=True, exist_ok=True)
            if os.path.realpath(cache) == str(cache):       # and not a link to somewhere else
                places["XDG_CACHE_HOME"] = str(cache)
        return places

    def _policy(self, args: dict) -> dict:
        places = self._places()
        write = {places[k] for k in ("TMPDIR", "XDG_CACHE_HOME") if k in places}
        write.add(str(self.home if args.get("wide") is True else self._folder(args)))
        # The markers are there, and no command may remove one.
        run_dir = Path(os.path.realpath(self.cfg.socket_path.parent))
        if any(run_dir.is_relative_to(os.path.realpath(place)) for place in write):
            raise ToolError(IN_RUN_DIR)
        # The secrets of resources, in both places (config.py), whatever else was approved. Also when a file is not there
        # yet: it can be written while the command runs.
        hide = {os.path.realpath(path) for path in (self.cfg.env_file, self.cfg.run_env_file) if path is not None}
        if args.get("private") is not True:
            for name in PRIVATE:
                hide |= {str(self.home / name), os.path.realpath(self.home / name)}
        return {"home": str(self.home), "write": sorted(write), "hide": sorted(hide - {"/", str(self.home)})}

    async def _op_later(self, call_id: str, args: dict, changes: list) -> ToolResult:
        """Files that run later, and have changed. ``known``: those that the user has been shown, as [path, version], which are
        then left out unless they have changed again.
        ``about``: others that the next card names. For all that are settings of git: the addresses in them. ``all``: of
        every repository, because it is not known what has changed."""
        known = args.get("known")
        shown = [(item[0], item[1]) for item in (known if isinstance(known, list) else []) if isinstance(item, list) and len(item) == 2]
        await asyncio.to_thread(self.watch.known, shown)
        await asyncio.to_thread(self.watch.begin)
        report = await asyncio.to_thread(self.watch.changed)
        meta = self._named(report)
        about = args.get("about")
        named = [p for p in [*meta["later"], *(about if isinstance(about, list) else [])] if isinstance(p, str)]
        # A file that leads to other settings can have changed all of them.
        everything = args.get("all") is True or any(p.rsplit("/", 1)[-1] in ("commondir", ".git") for p in named)
        # Settings can be in any file that others include. What holds none gives no addresses.
        settings = {str(p) for p in report.configs} | report.included
        configs = report.configs if everything else [p for p in (self.home / n for n in dict.fromkeys(named)) if str(p) in settings]
        meta["addresses"] = await asyncio.to_thread(addresses, [p for p in configs if p.is_file()], self._online._env()) if configs else []
        return ToolResult(ok=True, meta=meta)

    def _named(self, report: Report) -> dict:
        found = report.changed
        named: list[str] = []
        room = LATER_BYTES
        for path, version in list(found.items())[:MAX_LATER]:
            room -= len(json.dumps(path)) + len(version) + 6
            if room < 0:
                break                   # the others are named the next time, when these are known
            named.append(path)
        return {"watch": self.instance, "later": named, "later_versions": [found[path] for path in named], "later_count": len(found),
                "later_partial": report.partial or len(named) < min(len(found), 1), "later_problem": report.problem}

    async def _op_save(self, call_id: str, args: dict, changes: list) -> ToolResult:
        """The user's editor. ``version``: of the file as they got it; None when it must not be there yet."""
        path, text, version = self._path(args), args.get("content"), args.get("version")
        if not isinstance(text, str) or len(data := text.encode("utf-8")) > SAVE_BYTES:
            raise ToolError("This is too long to be saved here.")

        def save() -> ToolResult:
            with self._writing:
                return locked()

        def locked() -> ToolResult:
            now = None
            try:
                with os.fdopen(self._files()._open(path), "rb") as fh:
                    if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                        raise ToolError("This is not a file that can be edited.")
                    now = hashlib.sha256(fh.read(SAVE_BYTES * 4)).hexdigest()
            except FileNotFoundError:
                pass
            if now != version:
                return ToolResult(ok=False, text="The file has changed since it was opened.", meta={"conflict": True, "version": now})
            self._files().write(str(path), text)
            self.watch.accept(self.rel(path), data)
            return ToolResult(ok=True, meta={"version": hashlib.sha256(data).hexdigest(), "size": len(data)})
        return await asyncio.to_thread(save)

    async def _op_where(self, call_id: str, args: dict, changes: list) -> ToolResult:
        """Where a path really is, with links followed: what the server's rules are asked about."""
        path = self._path(args, default=".")
        return ToolResult(ok=True, meta={"path": self.rel(path), "exists": path.exists(), "folder": self.rel(self._folder(args))})

    async def _op_folder(self, call_id: str, args: dict, changes: list) -> ToolResult:
        """Check the folder of a session, and make it when it is not there."""
        path = self._folder(args)
        if not path.exists():
            path.mkdir(parents=True)
        if not path.is_dir():
            raise ToolError(f"{path} is a file, not a folder")
        return ToolResult(ok=True, text=self.rel(path), meta={"path": self.rel(path), "home": str(self.home)})

    async def _op_read(self, call_id: str, args: dict, changes: list) -> ToolResult:
        path = self._path(args)
        return await asyncio.to_thread(self._files().read, str(path), args.get("offset"), args.get("limit"))

    async def _op_list(self, call_id: str, args: dict, changes: list) -> ToolResult:
        path = self._path(args, default=".")
        if not path.is_dir():
            raise ToolError(f"{self.rel(path)} is not a folder")
        entries = await asyncio.to_thread(list_entries, path)
        lines = [e["name"] + ("/" if e["type"] == "dir" else "") for e in entries[:MAX_RESULTS * 2]]
        if len(entries) > len(lines):
            lines.append(f"[{len(entries) - len(lines)} more]")
        return ToolResult(ok=True, text="\n".join(lines) or "(empty folder)")

    def _walk(self, base: Path, limit: int = MAX_WALK, stop: threading.Event | None = None):
        """Files below ``base``, without the folders that hold no source code. Links are not followed. Raises
        _TooMuch after ``limit`` files and folders, after SEARCH_SECONDS, and when ``stop`` is set."""
        seen = 0
        end = time.monotonic() + SEARCH_SECONDS
        for folder, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            seen += 1 + len(names)
            if seen > limit or time.monotonic() > end or (stop is not None and stop.is_set()):
                raise _TooMuch
            for name in sorted(names):
                yield Path(folder) / name

    async def _op_glob(self, call_id: str, args: dict, changes: list) -> ToolResult:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ToolError("pattern is required")
        base = self._path(args, default=".")

        stop = self._live.get(call_id)
        partial = False

        def find() -> list[str]:
            nonlocal partial
            # "**/" may also stand for no folder at all, as everywhere else.
            forms = {pattern, pattern.replace("**/", "")}
            found = []
            try:
                for path in self._walk(base, stop=stop):
                    rel = os.path.relpath(path, base)
                    if self._hidden(path, args):
                        continue
                    if any(fnmatch.fnmatchcase(rel, p) or ("/" not in p and fnmatch.fnmatchcase(path.name, p)) for p in forms):
                        found.append((path.lstat().st_mtime if os.path.lexists(path) else 0, self._shown(path, args)))
            except _TooMuch:
                partial = True
            return [name for _, name in sorted(found, key=lambda item: -item[0])]
        names = await asyncio.to_thread(find)
        more = f"\n[{len(names) - MAX_RESULTS} more; use a narrower pattern]" if len(names) > MAX_RESULTS else ""
        if partial:
            more += "\n[not everything was searched: there are too many files; use a narrower path]"
        return ToolResult(ok=True, text=("\n".join(names[:MAX_RESULTS]) + more).strip("\n") or "No files match.")

    def _shown(self, path: Path, args: dict) -> str:
        return os.path.relpath(path, self._folder(args))

    async def _op_grep(self, call_id: str, args: dict, changes: list) -> ToolResult:
        """grep itself: a slow expression then holds up a process that can be stopped, not this daemon."""
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern or "\x00" in pattern:
            raise ToolError("pattern is required")
        base, folder = self._path(args, default="."), self._folder(args)
        argv = ["grep", "-rnHIE", "--null", *(f"--exclude-dir={d}" for d in sorted(SKIP_DIRS))]
        include = args.get("include")
        if isinstance(include, str) and include:
            argv.append(f"--include={include}")
        argv += ["-e", pattern, "--", os.path.relpath(base, folder)]
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(folder), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True, env={**self.cfg.child_env(with_secrets=False), "LC_ALL": "C.UTF-8"})
        self._searches[call_id] = proc
        data = b""
        slow = False

        async def read() -> bytes:
            got = b""
            assert proc.stdout is not None
            while len(got) < 512 * 1024:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                got += chunk
            return got
        try:
            data = await asyncio.wait_for(read(), SEARCH_SECONDS)
        except asyncio.TimeoutError:
            slow = True
        finally:
            self._searches.pop(call_id, None)
            await asyncio.shield(terminate_group(proc, proc.pid))
        if slow:
            raise ToolError(f"The search took longer than {SEARCH_SECONDS} s. Use a narrower path or a simpler pattern.")
        if proc.returncode == 2 and not data:
            raise ToolError("grep did not accept this. Check the pattern (extended regular expression) and the path.")
        lines: list[str] = []
        hidden: dict[str, bool] = {}
        for line in data.decode("utf-8", "replace").split("\n"):
            name, found, rest = line.partition("\x00")
            if not found:
                continue
            if name not in hidden:
                hidden[name] = self._hidden(Path(os.path.normpath(folder / name)), args)
            if not hidden[name]:
                lines.append(f"{os.path.normpath(name)}:{rest}")
        shown = [line if len(line) <= MAX_LINE else line[:MAX_LINE] + " [... line cut]" for line in lines[:MAX_RESULTS]]
        if len(lines) > MAX_RESULTS:
            shown.append("[more matches; use a narrower pattern or path]")
        return ToolResult(ok=True, text="\n".join(shown) or "No matches.")

    async def _op_write(self, call_id: str, args: dict, changes: list) -> ToolResult:
        return await self._change(args, changes, lambda tools, p: tools.write(p, args.get("content")), lambda before: args["content"])

    async def _op_edit(self, call_id: str, args: dict, changes: list) -> ToolResult:
        return await self._change(args, changes, lambda tools, p: tools.edit(
            p, args.get("old"), args.get("new"), args.get("replace_all") is True),
            lambda before: None if before is None else before.replace(args["old"], args["new"]))

    async def _change(self, args: dict, changes: list, work, after) -> ToolResult:
        """``after``: what has to be in the file then, from what was in it; None when that is not known."""
        path = self._path(args)

        def do() -> ToolResult:
            with self._writing:
                existed, before = path.exists(), self._text(path)
                result = work(self._files(), str(path))
                self._note(changes, path, existed, before)
                if args.get("approved") is True:        # there was a card for it
                    text = after(before)
                    if text is not None:
                        self.watch.accept(self.rel(path), text.encode("utf-8", "surrogatepass"))
                return result
        return await asyncio.to_thread(do)

    def _note(self, changes: list, path: Path, existed: bool, before: str | None) -> None:
        after, exists = self._text(path), path.exists()
        if existed == exists and before == after and before is not None:
            return
        changes.append({"path": self.rel(path), "before": before, "after": after, "existed": existed, "exists": exists})

    async def _op_exec(self, call_id: str, args: dict, changes: list) -> ToolResult:
        command, network = args.get("command"), args.get("network") is True
        if not isinstance(command, str) or not command.strip():
            raise ToolError("command is required")
        if not network:
            probe = await self._op_probe(call_id, {}, [])
            if not probe.meta["offline"]:
                raise ToolError("Not run: this command could not be cut off from the network. " + probe.text)
        folder = self._folder(args)
        if not folder.is_dir():
            raise ToolError(f"The folder of this session is not there any more: {self.rel(folder)}")
        stop = self._live.get(call_id)
        while self._one.locked():
            if stop is not None and stop.is_set():
                raise ToolError(STOPPED)
            await asyncio.sleep(0.05)
        # Held from the check until the command has ended: no other command can change anything in between.
        async with self._one:
            return await self._exec(call_id, command, network, folder, args, changes, stop)

    async def _exec(self, call_id: str, command: str, network: bool, folder: Path, args: dict, changes: list, stop: threading.Event | None) -> ToolResult:
        """``args["watch"]``: the start of programd that the server's last look was from, needed for the network. What has
        changed since then is not known to a later one, so a command without it, or with another one, is not run."""
        shell = self._online if network else self._offline
        if network:
            await self._nothing_left(stop)          # first: it could still change something
        before = await asyncio.to_thread(self._snapshot, folder, stop)
        if network:
            report = await asyncio.to_thread(self.watch.changed)
            if report.partial:
                raise ToolError(NOT_SEEN % report.problem if report.problem else TOO_MANY)
            if report.changed or args.get("watch") != self.instance:
                return ToolResult(ok=False, text=CHANGED, meta={**self._named(report), "changed": True})
            more = await asyncio.to_thread(git_settings, report.configs, shell._env())
        else:
            await asyncio.to_thread(self.watch.begin)
            # npm would otherwise write to its folder in the home folder each time, and complain.
            more = {**self._places(), "npm_config_logs_max": "0", "npm_config_update_notifier": "false"}
        policy = {} if network else await asyncio.to_thread(self._policy, args)
        try:
            timeout = int(args.get("timeout_s") or 120)
        except (TypeError, ValueError):
            timeout = 120
        if stop is not None and stop.is_set():
            raise ToolError(STOPPED)
        try:
            shell.policy, shell.more_env = policy, more
            shell.marker = "" if network else self._new_marker()
            started = False
            self._ran.add(call_id)
            try:
                result = await shell.exec(call_id, command, timeout, str(folder))
            except ToolError:
                self._ran.discard(call_id)  # the shell could not be started
                raise
            except asyncio.CancelledError:
                started = True              # perhaps: then the marker stays
                raise
            finally:
                if shell.marker and shell.marker not in shell.going and not started:
                    os.unlink(shell.marker)
        finally:
            self._settle()
            await asyncio.to_thread(self._compare, folder, before, changes)
        result.meta.update(self._named(await asyncio.to_thread(self.watch.changed)))
        return result

    def _snapshot(self, folder: Path, stop: threading.Event | None = None) -> dict[Path, tuple] | None:
        """path -> (what stat says, text). None when the folder is too big to keep an eye on."""
        found: dict[Path, tuple] = {}
        room = DIFF_TOTAL_BYTES
        try:
            for path in self._walk(folder, DIFF_FILES, stop):
                mark = self._mark(path)
                if mark is None:
                    continue
                text = self._text(path) if mark[1] <= min(room, DIFF_FILE_BYTES) else None
                room -= mark[1] if text is not None else 0
                found[path] = (mark, text)
        except _TooMuch:
            return None
        return found

    @staticmethod
    def _mark(path: Path) -> tuple | None:
        try:
            st = path.lstat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino) if stat.S_ISREG(st.st_mode) else None

    def _compare(self, folder: Path, before: dict[Path, tuple] | None, changes: list) -> None:
        if before is None:
            return
        try:
            now = {path: mark for path in self._walk(folder, DIFF_FILES * 2) if (mark := self._mark(path)) is not None}
        except _TooMuch:            # the command made a great many: then only what was there before
            now = {path: mark for path in before if (mark := self._mark(path)) is not None}
        for path in sorted({*before, *now}):
            old = before.get(path)
            if len(changes) >= MAX_CHANGES:
                return
            if old is None or now.get(path) != old[0]:
                self._note(changes, path, old is not None, old[1] if old else None)
