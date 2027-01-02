"""Two things that keep a command which nobody was asked about from acting through a later one (the Code tab).

``Watch`` notices changes to files that something runs or reads later by itself: start files of the shell, programs in
``~/bin``, hooks and settings of git, ``.envrc``, services of the user. The server shows them to the user before the
next command gets the network.

``git_settings`` are settings for git in a command with network. They count more than those of a repository, which an
earlier command may have written: no hooks, and nothing that a repository's own settings would have git run. Where git
sends things to can be set there as well (``addresses``); that cannot be taken back, so the card shows it."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import subprocess
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from cybertron_common.code_paths import START_FILES, WATCHED_FOLDERS, runs_later

MAX_ENTRIES = 2_000_000         # files and folders looked at in one round
SECONDS = 20
MAX_FOLDER = 5000               # files in one of the watched folders
MAX_REPOSITORIES = 1000         # files with settings of git
NO_HOOKS = "/dev/null"          # nothing can be put below it, by anybody


@dataclass(frozen=True)
class Report:
    """What one look at everything has found. Nothing in it changes afterwards."""
    changed: dict[str, str] = field(default_factory=dict)       # path -> which version of it
    partial: bool = False               # something could not be looked at, so there may be more
    problem: str = ""                   # what that was; "" when there were only too many files
    configs: tuple[Path, ...] = ()      # all files with settings of git
    included: frozenset[str] = frozenset()                      # and those that they include


def _version(mark: tuple | None) -> str:
    return "gone" if mark is None else hashlib.sha256(repr(mark).encode()).hexdigest()[:16]


class Watch:
    """Looks are made in threads, and the user's answers come in between. So there is one lock around all of it: nobody
    sees half a look, and an answer is about the version that was shown."""

    def __init__(self, home: Path):
        self.home = home
        self.seen: dict[str, tuple] | None = None
        self.pending: dict[str, tuple | None] = {}      # changed, and the user has not been told for certain -> how it is now
        self.accepted: dict[str, tuple] = {}    # how the user has left them, since the last look
        self.more: list[str] = []               # other folders where a command may have put a repository
        self.env: dict[str, str] = {"HOME": str(home), "PATH": "/usr/bin:/bin"}         # for git
        self.report = Report()
        self._lock = threading.Lock()

    def begin(self) -> None:
        """Remember how things are, unless that is known already."""
        with self._lock:
            if self.seen is None:
                self.seen, self.report = self._look()

    def changed(self) -> Report:
        """What has changed, below the home folder, and was not reported with ``known`` since."""
        with self._lock:
            before = self.seen
            now, look = self._look()
            # What is missing after a look that was not complete may only not have been reached: it stays as it was known.
            self.seen = {**(before or {}), **now} if look.partial else now
            if before is not None:
                for path in now.keys() if look.partial else before.keys() | now.keys():
                    mark = now.get(path)
                    if before.get(path) != mark and (path not in self.accepted or self.accepted[path] != mark):
                        self.pending[path] = mark
            for path in self.pending:
                if path in now or not look.partial:
                    self.pending[path] = now.get(path)
            self.accepted = {}
            self.report = replace(look, changed={path: _version(self.pending[path]) for path in sorted(self.pending)})
            return self.report

    def known(self, shown: list[tuple[str, str]]) -> None:
        """The user has seen these, as (path, version). One that has changed again since then stays."""
        with self._lock:
            for path, version in shown:
                if path in self.pending and _version(self.pending[path]) == version:
                    del self.pending[path]

    def accept(self, path: str, data: bytes) -> None:
        """This change is known to the user: they made it, or had a card for it. ``data``: what they have seen. When something
        else is in the file by now, a command was faster, and the next look reports it."""
        with self._lock:
            if self.seen is not None and (path in self.seen or runs_later(path)):
                with contextlib.suppress(OSError):          # then the next look reports it
                    mark = self._mark(str(self.home / path))
                    if mark is None or not stat.S_ISREG(mark[0]):
                        return
                    with os.fdopen(os.open(self.home / path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as fh:
                        same = fh.read(len(data) + 1) == data
                    if same and self._mark(str(self.home / path)) == mark:
                        self.accepted[path] = mark

    def _follow(self, found: dict[str, tuple], note, trouble, folders: list[str], others: list[str]) -> tuple[tuple[Path, ...], frozenset[str]]:
        """Every file that git takes settings from, wherever it is: ``.git`` files and ``commondir`` lead to other folders,
        and settings include other files. All of them are looked at for changes, but for those in ``others``, where
        commands put copies of repositories all the time: only what is set in them counts."""
        def leads_to(path: str | Path, prefix: bytes = b"") -> str:
            try:
                return pointer(path, prefix)
            except OSError as exc:
                trouble(path, exc)
                return ""

        def is_file(path: str) -> bool:
            try:
                return stat.S_ISREG(os.stat(path).st_mode)
            except OSError as exc:
                trouble(path, exc)
                return False
        todo = list(folders)
        for path in found:
            if path.rsplit("/", 1)[-1] == ".git":
                here = self.home / path
                to = leads_to(here, b"gitdir: ")
                todo.append(os.path.join(here.parent, to) if to else str(here))
        configs: dict[str, None] = {}
        included: list[str] = []
        seen: set[str] = set()
        for marked, places in ((True, todo), (False, list(others))):
            while places:
                folder = os.path.realpath(places.pop())         # as the kernel goes, also for ".." behind a link
                if folder in seen:
                    continue
                seen.add(folder)
                for name in ("config", "config.worktree", "commondir"):
                    path = os.path.join(folder, name)
                    if marked:
                        note(path)
                    if name != "commondir" and is_file(path):
                        configs[path] = None
                to = leads_to(os.path.join(folder, "commondir"))
                if to:
                    places.append(os.path.join(folder, to))
                try:
                    with os.scandir(os.path.join(folder, "worktrees")) as it:
                        places += [entry.path for entry in it]
                except OSError as exc:
                    trouble(os.path.join(folder, "worktrees"), exc)
            if marked:
                try:
                    included = [str(path) for path in _included([Path(p) for p in configs], self.env)]
                except subprocess.TimeoutExpired:
                    trouble("", OSError("git did not answer"))
                except OSError as exc:
                    trouble("", exc)
                for path in included:
                    note(path)
        return tuple(Path(p) for p in configs), frozenset(included)

    # -- looking ------------------------------------------------------------------------------------
    @staticmethod
    def _mark(path: str) -> tuple | None:
        """The time of the last change of the inode is in it: unlike the other one, a program cannot set it back. None when
        there is no such file. Raises OSError when that cannot be said."""
        try:
            st = os.lstat(path)
            mark: tuple = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
            if stat.S_ISLNK(st.st_mode):
                mark += (os.readlink(path),)
                with contextlib.suppress(*_NOT_THERE):
                    to = os.stat(path)
                    # A folder changes with every file in it. Which one it is counts here; the files are looked at by themselves.
                    mark += (to.st_ino,) if stat.S_ISDIR(to.st_mode) else (to.st_size, to.st_mtime_ns, to.st_ctime_ns, to.st_ino)
            return mark
        except _NOT_THERE:
            return None

    def _look(self) -> tuple[dict[str, tuple], Report]:
        found: dict[str, tuple] = {}
        end = time.monotonic() + SECONDS
        count = 0
        partial = False
        problem = ""

        def trouble(path: str | Path, exc: OSError) -> None:
            """Anything but "there is no such file" means that not everything was seen."""
            nonlocal partial, problem
            if not isinstance(exc, _NOT_THERE):
                partial = True
                problem = problem or ("%s: %s" % (self._name(str(path)), exc.strerror) if path and exc.strerror else str(exc))

        def note(path: str) -> None:
            try:
                mark = self._mark(path)
            except OSError as exc:
                trouble(path, exc)
                mark = (exc.errno,)
            if mark is not None:
                found[self._name(path)] = mark

        def own(path: str) -> bool:
            """Can a command have written there?"""
            return any((path + "/").startswith(place.rstrip("/") + "/") for place in (str(self.home), *self.more))

        def folder(path: str, hooks: bool = False) -> None:
            """Every file below. A folder that is a link counts as well, and what is in the one it leads to."""
            nonlocal partial, problem
            todo, seen, n = [path], set(), 0
            while todo:
                here = todo.pop()
                try:
                    if os.path.islink(here):
                        note(here)
                        real = os.path.realpath(here, strict=True)
                        if here != path and not own(real):
                            continue
                        here = real
                except OSError as exc:
                    trouble(here, exc)
                    continue
                if here in seen:
                    continue
                seen.add(here)
                for base, dirs, names in os.walk(here, onerror=lambda exc: trouble(exc.filename or here, exc)):
                    links = [os.path.join(base, d) for d in dirs if os.path.islink(os.path.join(base, d))]
                    todo += links
                    n += len(dirs) + len(names)
                    if n > MAX_FOLDER:
                        partial, problem = True, problem or "%s: too many files" % self._name(path)
                        return
                    for name in names:
                        if not (hooks and name.endswith(".sample")) and not name.startswith("known_hosts"):
                            note(os.path.join(base, name))

        def repository(path: str) -> None:
            if not path.startswith(str(self.home) + "/"):
                others.append(path)             # only for its settings; nothing else runs what is in there
                return
            folders.append(path)
            for name in ("config", "config.worktree", "info/attributes", "commondir", "gitdir"):
                note(os.path.join(path, name))
            folder(os.path.join(path, "hooks"), hooks=True)

        folders: list[str] = []
        others: list[str] = []
        try:
            found["."] = (stat.S_IMODE(os.stat(self.home).st_mode),)        # who may look into it
        except OSError as exc:
            trouble(self.home, exc)
        for name in START_FILES:
            note(str(self.home / name))
        for name in WATCHED_FOLDERS:
            folder(str(self.home / name))
        todo = [*self.more, str(self.home)]     # the last one first
        stores: set[str] = set()                # folders "objects" of repositories
        while todo:
            here = todo.pop()
            named = os.path.basename(here) == ".git"
            if named:
                repository(here)                # before it is listed: also when it cannot be
            try:
                with os.scandir(here) as it:
                    entries = [(entry, entry.is_dir(follow_symlinks=False)) for entry in it]
            except OSError as exc:
                trouble(here, exc)
                continue
            count += 1 + len(entries)
            if count > MAX_ENTRIES or time.monotonic() > end:
                partial = True
                break
            names = {entry.name for entry, _ in entries}
            bare = named or ("HEAD" in names and "objects" in names)    # also a module, or a bare one
            if bare and not named:
                repository(here)
            for entry, inside in entries:
                if entry.name == ".envrc" or (entry.name == ".git" and not inside):
                    note(entry.path)
                elif inside and not (here in stores and _STORE.fullmatch(entry.name)):
                    todo.append(entry.path)
                    if bare and entry.name == "objects":
                        stores.add(entry.path)
        configs, included = self._follow(found, note, trouble, folders, others)
        return found, Report({}, partial, problem[:300], configs, included)

    def _name(self, path: str) -> str:
        """Below the home folder from there on, and the whole path for others."""
        return os.path.relpath(path, self.home) if path.startswith(str(self.home) + "/") else path


_NOT_THERE = (FileNotFoundError, NotADirectoryError)
_STORE = re.compile(r"[0-9a-f]{2}|pack|info")           # all that git itself has in "objects"
POINTER_BYTES = 8192


def pointer(path: str | Path, prefix: bytes = b"") -> str:
    """Where a ``.git`` file or a ``commondir`` leads to, read as git reads it: all of it, without the line ends behind it. ""
    when there is none, or git would not take it. Raises OSError when it is longer than any path, or not clear."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return ""
        with open(path, "rb") as fh:
            data = fh.read(POINTER_BYTES + 1)
    except _NOT_THERE:
        return ""
    if len(data) > POINTER_BYTES:
        raise OSError("%s is too long" % path)
    if not data.startswith(prefix):
        return ""
    data = data[len(prefix):].rstrip(b"\r\n")
    if re.search(rb"[\0\r\n]", data):
        raise OSError("%s does not say clearly where it leads to" % path)
    return os.fsdecode(data)


# -- git --------------------------------------------------------------------------------------------
# Settings that name something to run -> what counts instead when a repository has one of them.
_RUNS = (
    (re.compile(r"alias\..+", re.S), ""),
    (re.compile(r"credential\.(.+\.)?helper", re.S), ""),             # an empty one takes back those before it
    (re.compile(r"core\.sshcommand"), "ssh"),
    (re.compile(r"core\.(askpass|gitproxy|alternaterefscommand)"), ""),
    (re.compile(r"core\.(pager|editor)|sequence\.editor|pager\..+", re.S), "cat"),
    (re.compile(r"filter\..+\.(clean|smudge|process)", re.S), ""),
    (re.compile(r"filter\..+\.required", re.S), "false"),
    (re.compile(r"gpg\.(openpgp\.)?program"), "gpg"),
    (re.compile(r"gpg\.x509\.program"), "gpgsm"),
    (re.compile(r"gpg\.ssh\.program"), "ssh-keygen"),
    (re.compile(r"gpg\..+\.program|lfs\.extension\..+\.(clean|smudge|process)|imap\.(.+\.)?tunnel", re.S), "false"),
    (re.compile(r"remote\..+\.uploadpack", re.S), "git-upload-pack"),
    (re.compile(r"remote\..+\.receivepack", re.S), "git-receive-pack"),
    (re.compile(r"submodule\..+\.update", re.S), "checkout"),
    (re.compile(r"diff\.external|remote\..+\.vcs|.+\.(command|cmd|driver|textconv|difffilter|defaultkeycommand|path|tocmd|cccmd|headercmd"
                r"|smtpserver|sendmailcmd|templatedir)", re.S), "false"),
)
_REFUSED = re.compile(r"gc\.recentobjectshook")         # runs something, and cannot be taken back: all that are set count
_ALWAYS = (("gc.auto", "0"), ("maintenance.auto", "false"), ("core.hooksPath", NO_HOOKS), ("core.fsmonitor", "false"), ("safe.bareRepository", "explicit"), ("protocol.ext.allow", "never"))
# These can be set at any time, so they count also when no repository has them now. The user's own come after them.
_FIRST = (("core.sshCommand", "ssh"), ("core.askPass", ""), ("core.pager", "cat"), ("core.editor", "cat"), ("sequence.editor", "cat"), ("credential.helper", ""))
_INCLUDE = re.compile(r"include\.path|includeif\..+\.path", re.S)
_NOT_A_COMMAND = re.compile(r"submodule\..+\.path|" + _INCLUDE.pattern, re.S)
_ADDRESS = re.compile(r"(?:url|https?)\..+|remote\..+\.(?:url|pushurl|proxy)|remote\.pushdefault|branch\..+\.(?:remote|pushremote)", re.S)
MAX_ADDRESSES = 20
CONFIG_BYTES = 4 * 1024 * 1024


def _list(args: list[str], env: dict[str, str], path: Path | None = None) -> list[tuple[str, str]]:
    """(key, value) of all settings. ``path``: the file they are in. Raises OSError when git cannot read them."""
    if path is not None:
        args = ["--file", str(path), *args]
    try:
        got = subprocess.run(["git", "config", *args, "--null", "--list"], env=env, cwd="/", stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=10)
    except FileNotFoundError:
        return []                       # no git: then there is nothing to protect it from
    if got.returncode != 0:
        if path is not None and not os.path.lexists(path):
            return []                   # it has just been removed
        said = got.stderr.decode("utf-8", "replace").strip().split("\n")[0]
        raise OSError("git could not read %s (%s)" % (path or "its settings", said[:200]))
    pairs = [item.partition("\n") for item in got.stdout.decode("utf-8", "surrogateescape").split("\x00") if item]
    return [(key, value) for key, _, value in pairs]


def _neutral(key: str) -> str | None:
    """What counts instead. git gives the first and the last part of a key in lower case."""
    if _NOT_A_COMMAND.fullmatch(key):
        return None
    return next((value for pattern, value in _RUNS if pattern.fullmatch(key)), None)


def _included(configs: list[Path], env: dict[str, str]) -> list[Path]:
    """The files that these include. git is only asked where the word is in the file."""
    out: dict[str, None] = {}
    todo = list(configs)
    while todo:
        path = todo.pop()
        try:
            if not stat.S_ISREG(os.stat(path).st_mode):
                continue
            with open(path, "rb") as fh:
                data = fh.read(CONFIG_BYTES + 1)
        except _NOT_THERE:
            continue
        if len(data) > CONFIG_BYTES:
            raise OSError("%s is too long" % path)
        if b"include" not in data.lower():
            continue
        for key, value in _list(["--no-includes"], env, path):
            if value and _INCLUDE.fullmatch(key):
                new = [one for one in _targets(path, value, env) if str(one) not in out]
                out.update(dict.fromkeys(map(str, new)))
                todo += new
                if len(out) > MAX_REPOSITORIES:
                    raise OSError("there are too many files with settings of git")
    return [Path(p) for p in out]


def _targets(path: Path, value: str, env: dict[str, str]) -> list[Path]:
    if value.startswith("%(") or (value.startswith("~") and not value.startswith("~/")):
        raise OSError("the settings of a git repository include a file that could not be found (%s)" % value[:200])
    if value.startswith("~/"):
        return [Path(env.get("HOME") or "/", value[2:])]
    places = dict.fromkeys(os.path.join(os.path.dirname(p), value) for p in (str(path), os.path.realpath(path)))
    # The folder as the kernel finds it, and the file by its own name, so that a link there is seen as one.
    return [Path(os.path.realpath(os.path.dirname(p)), os.path.basename(p)) for p in places]


def _settings(configs: Iterable[Path], env: dict[str, str]):
    """All settings in these files, and in those they include: whether or not the condition of an include is met."""
    todo, seen = list(configs), set()
    while todo:
        path = todo.pop(0)
        if str(path) in seen:
            continue
        seen.add(str(path))
        if len(seen) > MAX_REPOSITORIES:
            raise OSError("there are too many git repositories in the home folder to check their settings")
        for key, value in _list(["--no-includes"], env, path):
            yield key, value
            if value and _INCLUDE.fullmatch(key):
                todo += [one for one in _targets(path, value, env) if one.is_file()]


def git_settings(configs: Iterable[Path], env: dict[str, str]) -> dict[str, str]:
    """Environment variables for a command with network. Raises OSError when the repositories cannot be checked."""
    found: dict[str, str] = {}
    try:
        for key, _ in _settings(configs, env):
            if _REFUSED.fullmatch(key):
                raise OSError("a git repository in the home folder has the setting %s, which runs a program and cannot be turned off" % key)
            value = _neutral(key)
            if value is not None:
                found[key] = value
        # The user's own settings stay: no command can write those without a card. There may be none.
        own = _list(["--includes"], env)        # in "/", so without those of any repository
    except subprocess.TimeoutExpired:
        raise OSError("the settings of the git repositories could not be read") from None
    first = {key.lower(): value for key, value in _FIRST}
    pairs = [*_ALWAYS, *{**first, **found}.items()]
    last: dict[str, str] = {}
    for key, value in own:
        if key.startswith("credential."):       # those add up, and the empty one above took all of them back
            pairs.append((key, value))
        elif key in first or key in found:
            last[key] = value
    pairs += last.items()
    out = {"GIT_CONFIG_COUNT": str(len(pairs)), "GIT_PROXY_COMMAND": ""}        # of core.gitProxy the first one counts, not the last
    for n, (key, value) in enumerate(pairs):
        out["GIT_CONFIG_KEY_%d" % n], out["GIT_CONFIG_VALUE_%d" % n] = key, value
    return out


def addresses(configs: Iterable[Path], env: dict[str, str]) -> list[str]:
    """Where git would send things, as these files have it: "key = value", without passwords."""
    out: list[str] = []
    try:
        for key, value in _settings(configs, env):
            if _ADDRESS.fullmatch(key):
                value = "..." if key.endswith(("header", "cookiefile")) else re.sub(r"//[^/@\s]+@", "//...@", value)
                out.append("%s = %s" % (re.sub(r"//[^/@\s]+@", "//...@", key), value))
    except (OSError, subprocess.TimeoutExpired):
        out.append("(the settings could not be read)")
    # Those that change other addresses first, so that many harmless ones do not push them off the card.
    lines = sorted(dict.fromkeys(out), key=lambda line: not line.startswith(("url.", "http", "(")))
    return [line[:200] for line in lines[:MAX_ADDRESSES]] + (["(and %d more)" % (len(lines) - MAX_ADDRESSES)] if len(lines) > MAX_ADDRESSES else [])
