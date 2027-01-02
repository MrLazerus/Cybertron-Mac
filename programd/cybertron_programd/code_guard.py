"""Two things that keep a command which nobody was asked about from acting through a later one (the Code tab).

``Watch`` notices changes to files that something runs or reads later by itself: start files of the shell, programs in
``~/bin``, hooks and settings of git, ``.envrc``, services of the user. The server shows them to the user before the
next command gets the network.

``git_settings`` are settings for git in a command with network. They count more than those of a repository, which an
earlier command may have written: no hooks, and nothing that a repository's own settings would have git run. Where git
sends things to can be set there as well (``addresses``); that cannot be taken back, so the card shows it."""

from __future__ import annotations

import contextlib
import os
import re
import stat
import subprocess
import time
from pathlib import Path

from cybertron_common.code_paths import START_FILES, WATCHED_FOLDERS, runs_later

MAX_ENTRIES = 2_000_000         # files and folders looked at in one round
SECONDS = 20
MAX_FOLDER = 5000               # files in one of the watched folders
MAX_REPOSITORIES = 1000         # files with settings of git
NO_HOOKS = "/dev/null"          # nothing can be put below it, by anybody


class Watch:
    def __init__(self, home: Path):
        self.home = home
        self.seen: dict[str, tuple] | None = None
        self.partial = False
        self.pending: set[str] = set()          # changed, and the user has not been told for certain
        self.accepted: dict[str, tuple] = {}    # how the user has left them, since the last look
        self.more: list[str] = []               # other folders where a command may have put a repository
        self.configs: list[Path] = []           # all files with settings of git that the last look found
        self.included: set[str] = set()         # and those that they include
        self.env: dict[str, str] = {"HOME": str(home), "PATH": "/usr/bin:/bin"}         # for git

    def begin(self) -> None:
        """Remember how things are, unless that is known already."""
        if self.seen is None:
            self.seen, self.partial = self._look()

    def changed(self) -> list[str]:
        """What has changed, below the home folder, and was not reported with ``known`` since."""
        before = self.seen
        now, self.partial = self._look()
        # What is missing after a look that was given up may only not have been reached: it stays as it was known.
        self.seen = {**(before or {}), **now} if self.partial else now
        if before is not None:
            paths = now.keys() if self.partial else before.keys() | now.keys()
            self.pending |= {path for path in paths if before.get(path) != now.get(path) and (path not in self.accepted or self.accepted[path] != now.get(path))}
        self.accepted = {}
        return sorted(self.pending)

    def known(self, paths: list[str]) -> None:
        self.pending -= set(paths)

    def accept(self, path: str) -> None:
        """This change is known to the user: they made it, or had a card for it."""
        if self.seen is not None and (path in self.seen or runs_later(path)):
            mark = self._mark(str(self.home / path))
            if mark is not None:
                self.accepted[path] = mark

    def _follow(self, found: dict[str, tuple], note, folders: list[str], others: list[str]) -> None:
        """Every file that git takes settings from, wherever it is: ``.git`` files and ``commondir`` lead to other folders,
        and settings include other files. All of them are looked at for changes, but for those in ``others``, where
        commands put copies of repositories all the time: only what is set in them counts."""
        todo = list(folders)
        for path in found:
            if path.rsplit("/", 1)[-1] == ".git":
                here = self.home / path
                to = _first_line(here)
                todo.append(os.path.join(here.parent, to[7:].strip()) if to.startswith("gitdir:") else str(here))
        configs: dict[str, None] = {}
        seen: set[str] = set()
        self.included = set()
        for marked, places in ((True, todo), (False, list(others))):
            while places:
                folder = os.path.normpath(places.pop())
                if folder in seen:
                    continue
                seen.add(folder)
                for name in ("config", "config.worktree", "commondir"):
                    path = os.path.join(folder, name)
                    if marked:
                        note(path)
                    if name != "commondir" and os.path.isfile(path):
                        configs[path] = None
                to = _first_line(Path(folder, "commondir"))
                if to:
                    places.append(os.path.join(folder, to))
                with contextlib.suppress(OSError):
                    places += [entry.path for entry in os.scandir(os.path.join(folder, "worktrees"))]
            if marked:
                try:
                    for path in _included([Path(p) for p in configs], self.env):
                        note(str(path))
                        self.included.add(str(path))
                except (OSError, subprocess.TimeoutExpired):
                    pass                        # git_settings() refuses the command for the same reason
        self.configs = [Path(p) for p in configs]

    # -- looking ------------------------------------------------------------------------------------
    @staticmethod
    def _mark(path: str) -> tuple | None:
        """The time of the last change of the inode is in it: unlike the other one, a program cannot set it back."""
        try:
            st = os.lstat(path)
            mark: tuple = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
            if stat.S_ISLNK(st.st_mode):
                mark += (os.readlink(path),)
                if os.path.exists(path):
                    to = os.stat(path)
                    mark += (to.st_size, to.st_mtime_ns, to.st_ctime_ns, to.st_ino)
            return mark
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            return (exc.errno,)

    def _look(self) -> tuple[dict[str, tuple], bool]:
        found: dict[str, tuple] = {}
        end = time.monotonic() + SECONDS
        count = 0

        def note(path: str) -> None:
            mark = self._mark(path)
            if mark is not None:
                found[os.path.relpath(path, self.home) if path.startswith(str(self.home) + "/") else path] = mark

        def folder(path: str, hooks: bool = False) -> None:
            """Every file below; of a folder that is a link only the link."""
            if os.path.islink(path):
                note(path)
                return
            nonlocal partial
            n = 0
            for base, dirs, names in os.walk(path):
                for name in (*names, *(d for d in dirs if os.path.islink(os.path.join(base, d)))):
                    n += 1
                    if n > MAX_FOLDER:
                        partial = True
                        return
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

        partial = False
        folders: list[str] = []
        others: list[str] = []
        with contextlib.suppress(OSError):
            found["."] = (stat.S_IMODE(os.stat(self.home).st_mode),)        # who may look into it
        for name in START_FILES:
            note(str(self.home / name))
        for name in WATCHED_FOLDERS:
            folder(str(self.home / name))
        todo = [*self.more, str(self.home)]     # the last one first
        while todo:
            here = todo.pop()
            try:
                with os.scandir(here) as it:
                    entries = list(it)
            except OSError:
                continue
            count += 1 + len(entries)
            if count > MAX_ENTRIES or time.monotonic() > end:
                partial = True
                break
            names = {entry.name for entry in entries}
            bare = os.path.basename(here) == ".git" or ("HEAD" in names and "objects" in names)    # also a module, or a bare one
            if bare:
                repository(here)
            for entry in entries:
                inside = entry.is_dir(follow_symlinks=False)
                if entry.name == ".envrc" or (entry.name == ".git" and not inside):
                    note(entry.path)
                elif inside and not (bare and entry.name == "objects"):
                    todo.append(entry.path)
        self._follow(found, note, folders, others)
        return found, partial


def _first_line(path: Path) -> str:
    """Of a small file; "" when there is none."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return ""
        with open(path, "rb") as fh:
            return os.fsdecode(fh.read(4096)).split("\n", 1)[0]
    except (OSError, ValueError):
        return ""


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
    (re.compile(r"gpg\.(.+\.)?program", re.S), "gpg"),
    (re.compile(r"remote\..+\.uploadpack", re.S), "git-upload-pack"),
    (re.compile(r"remote\..+\.receivepack", re.S), "git-receive-pack"),
    (re.compile(r"submodule\..+\.update", re.S), "checkout"),
    (re.compile(r"diff\.external|remote\..+\.vcs|.+\.(command|cmd|driver|textconv|difffilter|defaultkeycommand|path|tocmd|cccmd"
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


def _list(args: list[str], env: dict[str, str]) -> list[tuple[str, str]]:
    try:
        got = subprocess.run(["git", "config", *args, "--null", "--list"], env=env, cwd="/", stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=10)
    except FileNotFoundError:
        return []                       # no git: then there is nothing to protect it from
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
            with open(path, "rb") as fh:
                if b"include" not in fh.read(4 * 1024 * 1024).lower():
                    continue
        except OSError:
            continue
        for key, value in _list(["--file", str(path), "--no-includes"], env):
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
    return [Path(p) for p in dict.fromkeys(os.path.normpath(os.path.join(os.path.dirname(p), value)) for p in (str(path), os.path.realpath(path)))]


def _settings(configs: list[Path], env: dict[str, str]):
    """All settings in these files, and in those they include: whether or not the condition of an include is met."""
    todo, seen = list(configs), set()
    while todo:
        path = todo.pop(0)
        if str(path) in seen:
            continue
        seen.add(str(path))
        if len(seen) > MAX_REPOSITORIES:
            raise OSError("there are too many git repositories in the home folder to check their settings")
        for key, value in _list(["--file", str(path), "--no-includes"], env):
            yield key, value
            if value and _INCLUDE.fullmatch(key):
                todo += [one for one in _targets(path, value, env) if one.is_file()]


def git_settings(configs: list[Path], env: dict[str, str]) -> dict[str, str]:
    """Environment variables for a command with network. Raises OSError when the repositories cannot be checked."""
    found: dict[str, str] = {}
    try:
        for key, _ in _settings(configs, env):
            if _REFUSED.fullmatch(key):
                raise OSError("a git repository in the home folder has the setting %s, which runs a program and cannot be turned off" % key)
            value = _neutral(key)
            if value is not None:
                found[key] = value
        # The user's own settings stay: no command can write those without a card.
        own = [*_list(["--system", "--includes"], env), *_list(["--global", "--includes"], env)]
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


def addresses(configs: list[Path], env: dict[str, str]) -> list[str]:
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
