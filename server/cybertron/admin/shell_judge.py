"""What a shell command does, as far as that can be told for certain without running it (SPEC section 13.4).

The judge knows a small part of the shell and a short list of commands, and says "unknown" for everything else: a
variable, a substitution, a script, a program it has never heard of. Unknown never means harmless. The caller asks
the user then. So a gap in what it understands costs a question, and not a deleted folder.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

READ, CHANGE, DELETE = "read", "change", "delete"
MAX_COMMAND = 20_000
MAX_BASES = 6


@dataclass(frozen=True)
class Effect:
    access: str                 # READ | CHANGE | DELETE
    path: str                   # as the program daemon resolves it: absolute, "~/...", or relative to the working directory
    tree: bool = False          # everything below it too
    inside: bool = False        # entries of this folder, not the folder itself: the command had a * there
    folder: bool = False        # mkdir: does nothing to what exists
    onto: bool = False          # a tree is laid over what is there, and a link in it can lead elsewhere


@dataclass
class Judgement:
    commands: list[list[str]] = field(default_factory=list)     # every simple command that was recognized
    effects: list[Effect] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)              # names of servers in its web addresses
    network: bool = False       # it contacts other computers, as far as is known
    unknown: str = ""           # why this is not everything that can happen; "" when it is


class _Unknown(Exception):
    pass


_GREP = ("abcEFGhHiIlLnoqrRsTUvVwxyzZP0123456789", "ABCm", 1, False)
_SUM = ("btz", "", 0, False)
# name: (options without a value, options with one, arguments in front of the paths, always a whole tree). Every other
# option is unknown: some read the names of more files from a file.
_READERS: dict[str, tuple[str, str, int, bool]] = {
    "ls": ("1aAbBcCdDfFgGhHiklLmnNopqQrRsStuUvxXZ", "IwT", 0, False), "cat": ("AbeEnstTuv", "", 0, False), "head": ("qvz0123456789", "nc", 0, False),
    "tail": ("fFqvzr0123456789", "ncs", 0, False), "wc": ("cmlLw", "", 0, False), "grep": _GREP, "egrep": _GREP, "fgrep": _GREP,
    "stat": ("Lft", "c", 0, False), "du": ("0abchHkmsSx", "dtB", 0, True), "df": ("ahHiklmPT", "Btx", 0, False), "realpath": ("eLmPqsz", "", 0, False),
    "readlink": ("efmnqsvz", "", 0, False), "cut": ("nsz", "dfcb", 0, False), "diff": ("abBcdeEilnNpqrstTuwy", "UCWIx", 0, True), "cmp": ("bls", "ni", 0, False),
    "md5sum": _SUM, "sha1sum": _SUM, "sha256sum": _SUM, "nl": ("p", "bdfhilnsvw", 0, False), "tac": ("br", "s", 0, False), "rev": ("", "", 0, False),
    "jq": ("acCeMnrsSj", "", 1, False), "file": ("bhikLNprsz", "", 0, False),
}
_LONG = frozenset({"--recursive", "--dereference-recursive", "--fixed-strings", "--reverse", "--extended-regexp", "--all", "--human-readable", "--ignore-case",
                   "--line-number", "--count", "--color", "--brief", "--invert-match", "--word-regexp", "--files-with-matches", "--summarize", "--bytes", "--version"})
_SAFE_DATE = re.compile(r"\+.*|-[uR]|-I[a-z]*|--utc|--iso-8601(=[a-z]+)?|--date=.*", re.S)
_SIMPLE_URL = re.compile(r"(?i)https?://[a-z0-9.-]+(:[0-9]+)?([/?#][^\s{}\[\]]*)?")
_DEVICES = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/stdin")
_QUIET = frozenset({"echo", "printf", "date", "whoami", "id", "uname", "sleep", "true", "false", ":", "basename", "dirname", "pwd", "seq",
                    "uptime", "free", "ps", "nproc", "arch", "groups", "tr", "which"})
_SAFE_SORT = re.compile(r"-[bdfghiMnrRsuVz]+")
_SAFE_FIND = {"-name": 1, "-iname": 1, "-path": 1, "-ipath": 1, "-type": 1, "-maxdepth": 1, "-mindepth": 1, "-mtime": 1, "-mmin": 1, "-size": 1,
              "-newer": 1, "-user": 1, "-group": 1, "-perm": 1, "-empty": 0, "-print": 0, "-print0": 0, "-not": 0, "-o": 0, "-a": 0, "-and": 0,
              "-or": 0, "-prune": 0, "-ls": 0, "-true": 0, "-delete": 0}
_RESERVED = frozenset({"if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac", "function", "select", "time",
                       "coproc", "!", "[[", "]]", "{", "}", "in"})
_DIGITS = re.compile(r"[0-9]+")
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
_URL = re.compile(r"(?i)\b(?:https?|ftp|ssh|git|wss?)://[^\s'\"<>|;&]+")


class _Word(str):
    """A word after quoting was removed. ``glob``: has a pattern character outside quotes. ``tilde``: begins with an unquoted ~."""
    glob = False
    tilde = False
    quoted = False


def _tokens(text: str) -> list:
    """Words, and operators as ("op", text). Raises _Unknown for everything the shell would expand."""
    out: list = []
    buf: list[str] = []
    started = glob = tilde = quoted = False
    i, n = 0, len(text)

    def end() -> None:
        nonlocal started, glob, tilde, quoted
        if started:
            word = _Word("".join(buf))
            word.glob, word.tilde, word.quoted = glob, tilde, quoted
            out.append(word)
        buf.clear()
        started = glob = tilde = quoted = False
    while i < n:
        ch = text[i]
        if ch in "\\'\"" and tilde and "/" not in buf:
            raise _Unknown("a quotation mark changes what its ~ means")
        if ch == "\\":
            if i + 1 >= n:
                raise _Unknown("it ends with a backslash")
            if text[i + 1] != "\n":
                buf.append(text[i + 1])
                started = quoted = True
            i += 2
            continue
        if ch == "'":
            stop = text.find("'", i + 1)
            if stop < 0:
                raise _Unknown("a quotation mark is not closed")
            buf.append(text[i + 1:stop])
            started = quoted = True
            i = stop + 1
            continue
        if ch == '"':
            i += 1
            started = quoted = True
            while i < n and text[i] != '"':
                if text[i] in "$`":
                    raise _Unknown("it uses variables or other commands inside it")
                if text[i] == "\\" and i + 1 < n and text[i + 1] in '"\\$`\n':
                    if text[i + 1] != "\n":
                        buf.append(text[i + 1])
                    i += 2
                    continue
                buf.append(text[i])
                i += 1
            if i >= n:
                raise _Unknown("a quotation mark is not closed")
            i += 1
            continue
        if ch in "$`":
            raise _Unknown("it uses variables or other commands inside it")
        if ch in "(){}":
            raise _Unknown("it has groups, functions or braces")
        if ch in " \t":
            end()
            i += 1
            continue
        if ch == "#" and not started:
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch in "\n;&|<>":
            number = "".join(buf) if started and not quoted and ch in "<>" and _DIGITS.fullmatch("".join(buf)) else ""
            if number:
                buf.clear()
                started = False
            end()
            for op in ("&>>", "<<<", "&&", "||", "|&", "&>", ">>", ">&", "<&", ">|", "<>", "<<", ";;", ";", "&", "|", "<", ">", "\n"):
                if text.startswith(op, i):
                    break
            if op in ("<<", "<<<", "<>", ";;", "|&", "<&"):
                raise _Unknown("it uses a part of the shell that is not checked")
            out.append(("op", op, number))
            i += len(op)
            continue
        if ch in "*?[":
            glob = True
        if ch == "~" and not started:
            tilde = True
        if not ch.isprintable():
            raise _Unknown("it has invisible characters")
        buf.append(ch)
        started = True
        i += 1
    end()
    return out


def hosts_of(text: str) -> list[str]:
    found = []
    for url in _URL.findall(text):
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        found.append((host or "?").rstrip(".").lower())
    return found


class _Judge:
    def __init__(self, cwd: str):
        self.out = Judgement()
        self.fallback: list[str] = []
        self.moved = False                  # something before put a link or a folder in a new place
        self.bases = [cwd]                  # where the command may be: "" is the working directory of the program's shell

    def unknown(self, why: str) -> None:
        self.out.unknown = self.out.unknown or why

    # -- paths -----------------------------------------------------------------------------------
    def place(self, word: str) -> list[str]:
        tilde = getattr(word, "tilde", False)
        if tilde and word != "~" and not word.startswith("~/"):
            raise _Unknown("it uses the home folder of somebody else, or a special folder")
        if word.startswith("/") or tilde:
            return [str(word)]
        # A quoted "~" is a file with that name. "./" keeps the daemon from reading it as the home folder.
        name = "./" + word if word.startswith("~") else str(word)
        return [base.rstrip("/") + "/" + name if base else name for base in self.bases]

    def effect(self, access: str, word: str, tree: bool = False, **more: bool) -> None:
        if word == "-" or word in _DEVICES:
            return
        if self.moved:                      # where its paths lead is looked up before the command runs
            self.unknown("an earlier part of it can change where a later path leads")
        if getattr(word, "glob", False):
            folder, _, last = word.rpartition("/")
            if access != DELETE or any(ch in folder for ch in "*?[") or last.startswith((".", "[")):
                raise _Unknown("a file pattern in it can mean more than one thing")
            part = _Word(folder or ("/" if word.startswith("/") else "."))
            part.tilde = word.tilde
            for path in self.place(part):
                self.special(path)
                self.out.effects.append(Effect(access, path, True, True))
            return
        for path in self.place(word):
            self.special(path)
            self.out.effects.append(Effect(access, path, tree, **more))

    def special(self, path: str) -> None:
        """/dev/tcp/<host>/<port> is a connection for bash, and /proc has links that mean something else to everybody who looks."""
        whole = "/" + posixpath.normpath(path).lstrip("/") if path.startswith("/") else ""
        if whole.startswith(("/dev/tcp", "/dev/udp")):
            self.out.network = True
            host = whole.split("/")[3:4]
            self.out.hosts += [h.rstrip(".").lower() for h in host]
            self.unknown("it opens a connection")
        elif whole in ("/dev", "/proc", "/sys") or whole.startswith(("/dev/", "/proc/", "/sys/")) and whole not in _DEVICES:
            self.unknown("it uses a special file of the system")

    # -- commands --------------------------------------------------------------------------------
    def simple(self, words: list, piped: bool, next_op: str) -> None:
        if not words:
            return
        first = words[0]
        if _ASSIGN.match(first):
            raise _Unknown("it sets variables")
        if first in _RESERVED or first.glob or first.tilde:
            raise _Unknown("it uses a part of the shell that is not checked")
        self.out.commands.append([str(w) for w in words])
        name = first.rpartition("/")[2]
        if "/" in first and first.rpartition("/")[0] not in ("/bin", "/usr/bin"):
            raise _Unknown("it starts a program that is not checked (%s)" % first)
        args = words[1:]
        if name == "cd":
            self.cd(args, piped, next_op)
            return
        handler = getattr(self, "_do_" + name.replace("-", "_"), None)
        if handler is not None:
            handler(args)
            if name in ("ln", "mv") or name == "cp" and any(a.startswith("-") and (set(a) & set("aRrd") or a.startswith("--")) for a in args):
                self.moved = True
        elif name in _READERS:
            self._read(name, args)
        elif name not in _QUIET:
            raise _Unknown("Cybertron cannot look inside \"%s\"" % name[:40])
        elif name == "printf" and any(a.startswith("-v") for a in args):
            raise _Unknown("it sets variables")
        elif name == "date" and not all(_SAFE_DATE.fullmatch(a) or (at and args[at - 1] == "-d") or a == "-d" for at, a in enumerate(args)):
            raise _Unknown("an option in it is not checked")

    def cd(self, args: list, piped: bool, next_op: str) -> None:
        words = [a for a in args if a != "--"]
        if piped or len(words) > 1 or (words and (words[0].startswith("-") or words[0].glob or ".." in words[0].split("/"))):
            raise _Unknown("it changes the folder in a way that is not checked")
        target = words[0] if words else _tilde()
        new = self.place(target)
        if next_op == "&&":                 # what follows only runs in the new folder; after the chain it can be either
            self.fallback, self.bases = _union(self.fallback, self.bases), new
        else:
            self.bases = _union(self.bases, new)
        if len(self.bases) > MAX_BASES:
            raise _Unknown("it changes the folder too often")

    def split(self, args: list, allowed: str, longs: tuple[str, ...] = (), valued: str = "") -> tuple[set[str], list]:
        """(short options, other words). An option that is not known raises: it could change what the command does."""
        options: set[str] = set()
        rest: list = []
        todo = list(args)
        while todo:
            word = todo.pop(0)
            if word == "--":
                rest += todo
                break
            if word.startswith("--"):
                if word not in longs:
                    raise _Unknown("an option in it is not checked (%s)" % word[:40])
                options.add(word)
            elif word.startswith("-") and len(word) > 1:
                for at, letter in enumerate(word[1:], 1):
                    if letter in valued:
                        options.add(letter)
                        if at == len(word) - 1 and todo:
                            todo.pop(0)
                        break
                    if letter not in allowed:
                        raise _Unknown("an option in it is not checked (%s)" % word[:40])
                    options.add(letter)
            else:
                rest.append(word)
        return options, rest

    def _read(self, name: str, args: list) -> None:
        plain, valued, skip, tree = _READERS[name]
        rest: list = []
        todo = list(args)
        ended = False
        recursive = tree
        follows = name == "diff"            # also links that it meets inside a folder
        while todo:
            word = todo.pop(0)
            if ended or not word.startswith("-") or word == "-":
                rest.append(word)
            elif word == "--":
                ended = True
            elif word.startswith("--"):
                # Long options can be shortened, so a list of the bad ones would never be complete.
                if word not in _LONG or name in ("file", "jq"):
                    raise _Unknown("an option in it is not checked (%s)" % word[:40])
                recursive = recursive or word in ("--recursive", "--dereference-recursive")
                follows = follows or word == "--dereference-recursive"
            else:
                for at, letter in enumerate(word[1:], 1):
                    if letter in valued:
                        if at == len(word) - 1 and todo:
                            todo.pop(0)
                        break
                    if letter not in plain:
                        raise _Unknown("an option in it is not checked (%s)" % word[:40])
                    recursive = recursive or letter in "rR"
                    follows = follows or letter == "R" and "grep" in name or letter == "L" and name == "ls"
        paths = rest[skip:]
        if not paths and (recursive or name == "ls"):
            paths = [_Word(".")]
        for word in paths:
            self.effect(READ, word, recursive)
        if recursive and follows and name != "diff":
            raise _Unknown("it follows links inside the folder")

    def _do_rm(self, args: list) -> None:
        options, rest = self.split(args, "rRfidvI", ("--recursive", "--force", "--verbose", "--dir", "--one-file-system", "--preserve-root"))
        for word in rest:
            self.effect(DELETE, word, bool(options & {"r", "R", "--recursive"}))

    def _do_rmdir(self, args: list) -> None:
        options, rest = self.split(args, "v", ("--verbose", "--ignore-fail-on-non-empty"))
        for word in rest:
            self.effect(DELETE, word)

    def _do_unlink(self, args: list) -> None:
        for word in self.split(args, "")[1]:
            self.effect(DELETE, word)

    def _do_shred(self, args: list) -> None:
        for word in self.split(args, "fuvz", valued="n")[1]:
            self.effect(DELETE, word)
            self.effect(CHANGE, word)

    def _into(self, rest: list, source: str, tree: bool) -> None:
        if len(rest) < 2:
            return
        for word in rest[:-1]:
            self.effect(source, word, tree)
            if source == DELETE:            # in its new place it could be read without anybody noticing
                self.effect(READ, word, tree)
            if word.glob:
                raise _Unknown("a file pattern in it can mean more than one thing")
        target = rest[-1]
        if target.glob:
            raise _Unknown("a file pattern in it can mean more than one thing")
        # Into a folder that exists, or onto the name itself: which of them is only known when it runs.
        self.effect(CHANGE, target)
        for word in rest[:-1]:
            inner = _Word(target.rstrip("/") + "/" + (word.rstrip("/").rpartition("/")[2] or "x"))
            inner.tilde = target.tilde
            self.effect(CHANGE, inner, tree, onto=tree and source == READ)

    def _do_mv(self, args: list) -> None:
        self._into(self.split(args, "finvu", ("--force", "--no-clobber", "--verbose", "--update"))[1], DELETE, True)

    def _do_cp(self, args: list) -> None:
        options, rest = self.split(args, "rRafinpuvd", ("--recursive", "--archive", "--force", "--no-clobber", "--verbose", "--update"))
        self._into(rest, READ, bool(options & {"r", "R", "a", "--recursive", "--archive"}))

    def _do_ln(self, args: list) -> None:
        options, rest = self.split(args, "sfnv", ("--symbolic", "--force", "--verbose"))
        if not options & {"s", "--symbolic"} or len(rest) != 2:
            raise _Unknown("a hard link gives a file a second place")
        self.effect(CHANGE, rest[1])
        inner = _Word(rest[1].rstrip("/") + "/" + (rest[0].rstrip("/").rpartition("/")[2] or "x"))
        inner.tilde = rest[1].tilde
        self.effect(CHANGE, inner)

    def _do_mkdir(self, args: list) -> None:
        for word in self.split(args, "pv", ("--parents", "--verbose"), valued="m")[1]:
            self.effect(CHANGE, word, folder=True)

    def _do_touch(self, args: list) -> None:
        for word in self.split(args, "acmh", valued="dt")[1]:
            self.effect(CHANGE, word)

    def _do_tee(self, args: list) -> None:
        for word in self.split(args, "ai", ("--append",))[1]:
            self.effect(CHANGE, word)

    def _do_truncate(self, args: list) -> None:
        for word in self.split(args, "c", valued="s")[1]:
            self.effect(CHANGE, word)

    def _do_chmod(self, args: list) -> None:
        mode = [a for a in args if re.fullmatch(r"-[rwxXst,ugoa+=-]+", a)]
        options, rest = self.split([a for a in args if a not in mode], "Rvcf", ("--recursive", "--verbose"))
        for word in rest if mode else rest[1:]:
            self.effect(CHANGE, word, bool(options & {"R", "--recursive"}))

    def _do_sort(self, args: list) -> None:
        for word in args:
            if word.startswith("-") and word != "-" and not _SAFE_SORT.fullmatch(word):
                raise _Unknown("an option in it is not checked (%s)" % word[:40])
            if not word.startswith("-"):
                self.effect(READ, word)

    def _do_uniq(self, args: list) -> None:
        options, rest = self.split(args, "cdui")
        for word, access in zip(rest, (READ, CHANGE)):
            self.effect(access, word)

    def _do_find(self, args: list) -> None:
        roots: list = []
        todo = list(args)
        while todo and not todo[0].startswith(("-", "!", "(")):
            roots.append(todo.pop(0))
        deletes = False
        while todo:
            word = todo.pop(0)
            if word == "!":
                continue
            if word not in _SAFE_FIND:
                raise _Unknown("an option in it is not checked (%s)" % word[:40])
            deletes = deletes or word == "-delete"
            if _SAFE_FIND[word] and todo:
                todo.pop(0)
        for root in roots or [_Word(".")]:
            self.effect(DELETE if deletes else READ, root, True)

    def _web(self, name: str, args: list) -> None:
        self.out.network = True
        hosts = [host for word in args for host in hosts_of(word)]
        self.out.hosts += hosts
        plain = [a for a in args if not a.startswith("-")]
        if not plain or not all(_SIMPLE_URL.fullmatch(a) and len(hosts_of(a)) == 1 for a in plain) or any(a.startswith("-") and not re.fullmatch(r"-[sSfILv]+|--silent|--fail|--head|--show-error", a)
                                                        for a in args) or name == "wget":
            raise _Unknown("what it fetches or saves is not checked")

    def _do_curl(self, args: list) -> None:
        self._web("curl", args)

    def _do_wget(self, args: list) -> None:
        self._web("wget", args)

    # -- the whole -------------------------------------------------------------------------------
    def run(self, text: str) -> Judgement:
        if len(text) > MAX_COMMAND:
            self.unknown("it is too long")
            return self.out
        try:
            tokens = _tokens(text)
        except _Unknown as exc:
            self.unknown(str(exc))
            self.out.hosts += hosts_of(text)
            self.guess(text)
            return self.out
        words: list = []
        last_op = ""
        at = 0
        while at <= len(tokens):
            token = tokens[at] if at < len(tokens) else ("op", "end", "")
            at += 1
            if not isinstance(token, tuple):
                words.append(token)
                continue
            op = token[1]
            if op in (">", ">>", ">|", "<", "&>", "&>>", ">&"):
                target = tokens[at] if at < len(tokens) else None
                at += 1
                if target is None or isinstance(target, tuple):
                    self.unknown("a part of it is missing")
                    continue
                if op == ">&" and _DIGITS.fullmatch(target):
                    continue
                self.attempt(lambda: self.effect(READ if op == "<" else CHANGE, target))
                continue
            mine = words
            self.attempt(lambda: self.simple(mine, op == "|" or last_op == "|", op))
            if op != "&&" and self.fallback:
                self.bases, self.fallback = _union(self.fallback, self.bases), []
            words, last_op = [], op
        return self.out

    def attempt(self, job) -> None:
        """What one part cannot tell must not hide what another part plainly does."""
        try:
            job()
        except _Unknown as exc:
            self.unknown(str(exc))

    def guess(self, text: str) -> None:
        """The words at the places of commands, for a text that could not be taken apart. Only good for finding, never for clearing."""
        for part in re.split(r"[\n;&|(){}`]+|\$\(", text):
            words = [w.strip("'\"") for w in part.split()[:12]]
            while words and (_ASSIGN.match(words[0]) or words[0] in _RESERVED):
                words.pop(0)
            if words:
                self.out.commands.append(words)


def _union(one: list[str], two: list[str]) -> list[str]:
    return list(dict.fromkeys(one + two))


def _tilde() -> _Word:
    word = _Word("~")
    word.tilde = True
    return word


def judge(command: str, cwd: str = "") -> Judgement:
    """``cwd``: the folder the tool call itself asks for; "" for where the program's shell is."""
    return _Judge(str(cwd or "")).run(str(command))
