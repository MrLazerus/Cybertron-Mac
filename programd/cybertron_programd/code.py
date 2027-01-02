"""What the coding agent of the Code tab does in the program's home: ``POST /v1/code``.

    {"op": "...", "call_id": "...", "args": {...}} -> {"ok", "text", "meta", "changes"}

The agent itself is in the control server (``server/cybertron/code_agent.py``), which decides what may run
and asks the user. Here are the hands: files below the home folder, searching, and commands. A command runs
without any network (``offline.py``) unless the server says ``network: true``, which it does only after an
approval. When the network cannot be cut off, a command without that is refused, not run anyway.

``changes`` is what the call did to text files: ``{"path", "before", "after"}``, with None for a file that
was not there. ``path`` is relative to the home folder."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .config import Config
from .files import FileTools, PathOutsideHome, confine_to_home, list_entries
from .offline import CHECK_OK
from .result import ToolError, ToolResult, fail
from .shell import ShellManager, terminate_group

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

STOPPED = "Stopped before it was run."


class _TooMuch(Exception):
    """A walk over folders that was given up: too many, too slow, or stopped."""


class CodeShell(ShellManager):
    """Its own shell, so that the folder the chat works in does not move."""

    def __init__(self, cfg: Config, offline: bool):
        super().__init__(cfg)
        self.offline = offline

    def _argv(self, script: str) -> list[str]:
        plain = super()._argv(script)
        # -I -S: nothing in the program's home can get into the helper before the filter is in place.
        return [sys.executable, "-I", "-S", str(OFFLINE), "--", *plain] if self.offline else plain


class CodeTools:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.home = Path(os.path.realpath(cfg.home))
        self._online = CodeShell(cfg, offline=False)
        self._offline = CodeShell(cfg, offline=True)
        self._searches: dict[str, asyncio.subprocess.Process] = {}
        self._can_cut: bool | None = None
        self._live: dict[str, threading.Event] = {}     # calls under way; set = it has to stop
        self._early: dict[str, None] = {}               # cancelled before they arrived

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
        """The user's rules about reading, for searches that come across many files: pairs of pattern and
        "is it refused", the last one that matches counts. The same as code_rules.py in the server."""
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
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
            with os.fdopen(fd, "rb") as fh:
                real = os.readlink(f"/proc/self/fd/{fd}") if sys.platform.startswith("linux") else os.path.realpath(path)
                if not real.startswith(str(self.home) + os.sep):
                    return None
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size > DIFF_FILE_BYTES:
                    return None
                data = fh.read(DIFF_FILE_BYTES + 1)
        except OSError:
            return None
        if b"\x00" in data or len(data) > DIFF_FILE_BYTES:
            return None
        return data.decode("utf-8", "replace")

    def _files(self) -> FileTools:
        return FileTools(self.cfg, lambda: self.home)

    # -- operations --------------------------------------------------------------------------------
    async def _op_probe(self, call_id: str, args: dict, changes: list) -> ToolResult:
        """Can a command be cut off from the network here? Tried, not guessed."""
        if not self._can_cut:
            self._can_cut, detail = False, ""
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-S", str(OFFLINE), "--check", stdin=asyncio.subprocess.DEVNULL,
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
        shown = [line if len(line) <= MAX_LINE else line[:MAX_LINE] + " [...]" for line in lines[:MAX_RESULTS]]
        if len(lines) > MAX_RESULTS:
            shown.append("[more matches; use a narrower pattern or path]")
        return ToolResult(ok=True, text="\n".join(shown) or "No matches.")

    async def _op_write(self, call_id: str, args: dict, changes: list) -> ToolResult:
        return await self._change(self._path(args), changes, lambda tools, p: tools.write(p, args.get("content")))

    async def _op_edit(self, call_id: str, args: dict, changes: list) -> ToolResult:
        return await self._change(self._path(args), changes, lambda tools, p: tools.edit(
            p, args.get("old"), args.get("new"), args.get("replace_all") is True))

    async def _change(self, path: Path, changes: list, work) -> ToolResult:
        def do() -> ToolResult:
            existed, before = path.exists(), self._text(path)
            result = work(self._files(), str(path))
            self._note(changes, path, existed, before)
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
        before = await asyncio.to_thread(self._snapshot, folder, stop)
        shell = self._online if network else self._offline
        try:
            timeout = int(args.get("timeout_s") or 120)
        except (TypeError, ValueError):
            timeout = 120
        if stop is not None and stop.is_set():
            raise ToolError(STOPPED)
        try:
            result = await shell.exec(call_id, command, timeout, str(folder))
        finally:
            await asyncio.to_thread(self._compare, folder, before, changes)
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
