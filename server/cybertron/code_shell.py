"""Reads a bash command line, for the rules of the Code tab (code_rules.py).

``read`` splits it into single commands as bash would: quotes, escapes, comments, redirections, here-documents and
substitutions. It looks into what runs another command (``env``, ``xargs``, ``sh -c``, ``find -exec``, ...), and it says
when something cannot be known from the text: ``doubt``. It does not guess. A rule that forbids something, or that
wants a card for it, then means a card for the whole command."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_DEPTH = 8
MAX_PARTS = 1500
MAX_WRAPPERS = 30               # around one command
_OTHER_SYNTAX = ("fish", "csh", "tcsh", "rc", "es")      # shells that read a text in another way than bash
SHELLS = ("bash", "sh", "zsh", "dash", "ksh", "ash", "rbash", "bash-static", "zsh-static", "ksh93", "ksh2020", "rksh", "rksh93", "rzsh", "mksh",
          "mksh-static", "lksh", "pdksh", "oksh", "loksh", "posh", "yash", "osh", "sash", *_OTHER_SYNTAX)

_KEYWORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "}", "coproc", "fi", "done", "esac"}
WRAPPERS = {            # commands that run another one -> their options that take a value
    "env": {"-u", "--unset", "-C", "--chdir"}, "timeout": {"-s", "--signal", "-k", "--kill-after"}, "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "--class", "--classdata"}, "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "xargs": {"-I", "-n", "-P", "-L", "-d", "-a", "-s", "-E", "--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars"},
    "time": {"-f", "-o", "--format", "--output"}, "exec": {"-a"}, "command": set(), "nohup": set(), "builtin": set(), "setsid": set(),
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "--user", "--group", "--host", "--prompt", "--chdir"}, "doas": {"-u", "-C"}}
# They run something else too, in ways that are not followed here.
_RUNNERS = frozenset((
    "busybox", "toybox", "script", "watch", "parallel", "chroot", "unshare", "nsenter", "flock", "strace", "ltrace", "gdb", "lldb", "runuser",
    "setpriv", "chrt", "taskset", "numactl", "systemd-run", "dbus-run-session", "ssh-agent", "xvfb-run", "fakeroot", "fakechroot", "proot",
    "firejail", "bwrap", "start-stop-daemon", "entr", "expect", "unbuffer", "rlwrap", "setarch", "linux32", "linux64", "prlimit", "capsh",
    "su", "pkexec", "sg", "newgrp", "at", "batch", "crontab", "screen", "tmux", "dtach", "catchsegv", "valgrind", "perf", "choom", "trickle",
    "alias", "trap", "enable", "hash", "complete", "bind", "shopt", "mapfile", "readarray", "fc", "softlimit", "chpst", "setuidgid", "gosu",
    "pwsh", "powershell", "nu", "elvish", "xonsh", "ysh", "tclsh", "emacs", "vim", "vi", "nvim", "ex", "ed", "m4", "let", "compgen"))
_INTERPRETERS = re.compile(r"(?:python|pypy|perl|ruby|node|nodejs|php|lua|luajit|deno|bun|Rscript)[\d.]*")
_VALUE_OPTIONS = {"-W", "-X", "-I", "-r", "--require", "--import", "--loader", "--check-hash-based-pycs"}      # of interpreters
_INLINE = re.compile(r"-[a-zA-Z]*[ceErRp]\w*|--eval(=.*)?|--print(=.*)?|--exec(=.*)?|eval", re.S)
_STEERING = re.compile(r"(?:PATH|HOME|PS4|IFS|ENV|BASH_\w+|PROMPT_COMMAND|SHELLOPTS|BASHOPTS|LD_\w+|GIT_\w+|PYTHON\w*|PERL5\w*|RUBY\w*|NODE_OPTIONS"
                       r"|EDITOR|VISUAL|PAGER|SHELL|MANPAGER|LESSOPEN)\+?=.*", re.S)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\])?\+?=.*", re.S)
_REDIRECTION = re.compile(r"&>>|&>|<<<|<<-|<<|<>|<&|>&|>>|>\||>|<")
_VARIABLE = re.compile(r"\$(?:[A-Za-z_]\w*|[0-9@*#?$!-])")
_BRACES = re.compile(r"\{[^{}\s]*(?:,|\.\.)[^{}\s]*")
_RUN_LATER = re.compile(r"\$\(|`")           # in quotes this is only text, but a builtin that does sums would run it
_DOCUMENT = re.compile(r"(?<!<)<<(?!<)")
_SUMS = re.compile(r"-(?:eq|ne|lt|le|gt|ge|v)")
_KNOWN_TAR = re.compile(r"--(?:exclude|strip|directory|file|verbose|list|create|extract|get|append|update|gzip|xz|zstd|bzip2|lzma|help|no-same|same-|preserve"
                        r"|transform|xform|mtime|owner|group|mode|numeric|sort|wildcards|keep|overwrite|totals|one-file|files-from|null)[\w-]*(?:=.*)?", re.S)


class _Unreadable(Exception):
    pass


@dataclass
class Word:
    text: str = ""              # without quotes; what is not known stays as it is written
    head: str | None = None     # the text before the first thing that is not known; None when all of it is known
    plain: bool = True          # no quotes or backslashes
    open: bool = False          # a part of it can be anything, not only what fits a pattern like *.py
    bare: str = ""              # with an x for everything in quotes, and for what is not known
    said: str = ""              # only what is known


@dataclass
class Redirection:
    op: str
    target: Word | None = None

    @property
    def writes(self) -> bool:
        """Does it make or change a file? Not when it only connects one open file with another, or throws away."""
        if self.op in ("<", "<<", "<<-", "<<<", "<&"):
            return False
        if self.target is None:
            return True
        if self.op == ">&" and self.target.head is None and re.fullmatch(r"\d+-?|-", self.target.text):
            return False
        return self.target.head is not None or self.target.text not in ("/dev/null", "/dev/stdout", "/dev/stderr")


@dataclass
class Simple:
    words: list[Word] = field(default_factory=list)
    redirections: list[Redirection] = field(default_factory=list)
    fed: bool = False           # its input comes from a pipe
    raw: str = ""


@dataclass
class Group:
    """One command as it stands there, and the commands it is known to run."""
    raw: str
    forms: list[list[Word]] = field(default_factory=list)
    values: list[str] = field(default_factory=list)     # of variables that are set for it


@dataclass
class Reading:
    groups: list[Group] = field(default_factory=list)
    redirections: list[Redirection] = field(default_factory=list)
    words: list[Word] = field(default_factory=list)     # of all commands
    folders: list[str] = field(default_factory=list)    # where "cd" goes
    doubt: bool = False
    muddled: bool = False       # where one command ends and the next begins is a part of the doubt
    _count: int = 0


class _Lexer:
    def __init__(self, text: str):
        self.s, self.i = text, 0
        self.out: list[Simple] = []
        self.inner: list[str] = []              # what stands in substitutions
        self.doubt = False
        self.now = Simple()
        self.word: Word | None = None
        self.start = 0
        self.test = False                       # between [[ and ]], where < and && are no operators of the shell
        self.waiting: list[tuple[Redirection, bool]] = []       # here-documents whose text is still to come
        self.target: Redirection | None = None

    # -- pieces -----------------------------------------------------------------------------------
    def put(self, text: str, quoted: bool = False) -> None:
        if self.word is None:
            self.word = Word()
        self.word.text += text
        self.word.said += text
        self.word.bare += "x" if quoted else text

    def unknown(self, text: str) -> None:
        """Something whose value is not known. ``text``: as it is written."""
        self.put("")
        assert self.word is not None
        if self.word.head is None:
            self.word.head = self.word.text
        self.word.open |= text not in ("*", "?", "[") and not (text in ("$HOME", "${HOME}") and not self.word.text)
        self.word.text += text
        self.word.bare += "x"
        self.word.said += " "

    def quoted(self) -> None:
        self.put("", quoted=True)
        assert self.word is not None
        self.word.plain = False

    def end_word(self) -> None:
        if self.word is None:
            return
        word, self.word = self.word, None
        if _BRACES.search(word.bare) or _RUN_LATER.search(word.said):
            self.doubt = True
        if self.target is not None:
            self.target.target = word
            self.target = None
        else:
            if word.plain and word.text == "[[" and all(w.plain and w.text in _KEYWORDS for w in self.now.words):
                self.test = True
            elif word.plain and word.text == "]]":
                self.test = False
            self.now.words.append(word)

    def end_command(self, piped: bool = False) -> None:
        self.end_word()
        if self.target is not None:
            raise _Unreadable
        if self.now.words or self.now.redirections:
            self.now.raw = self.s[self.start:self.i].strip()
            self.out.append(self.now)
        self.now, self.test = Simple(fed=piped), False

    def closing(self, opener: str, closer: str) -> str:
        """The text up to the bracket that belongs to the one before ``self.i``; goes behind it."""
        depth, start = 1, self.i
        s, n = self.s, len(self.s)
        while self.i < n:
            c = s[self.i]
            if c == "\\":
                self.i += 1
            elif c == "'":
                self.i = s.find("'", self.i + 1)
                if self.i < 0:
                    raise _Unreadable
            elif c == '"':
                self.i += 1
                while self.i < n and s[self.i] != '"':
                    self.i += 2 if s[self.i] == "\\" else 1
                if self.i >= n:
                    raise _Unreadable
            elif opener == "(" and _DOCUMENT.match(s, self.i):
                self.doubt = True                       # its text may hold brackets and quotes that do not count
            elif c == "#" and opener == "(" and s[self.i - 1] in " \t\n;(":
                self.doubt = True                       # a comment may hold brackets and quotes that do not count
            elif c == opener:
                depth += 1
            elif c == closer:
                depth -= 1
                if not depth:
                    self.i += 1
                    return s[start:self.i - 1]
            self.i += 1
        raise _Unreadable

    def dollar(self, quoted: bool) -> None:
        s, at = self.s, self.i
        if s.startswith("\\\n", at + 1):
            self.doubt = True                           # bash takes the line end out first: "(" may follow
        if s.startswith("$((", at):
            self.i += 2
            text = self.closing("(", ")")
            self.sum(text)
            self.unknown(s[at:self.i])
        elif s.startswith("$(", at):
            self.i += 2
            text = self.closing("(", ")")
            if re.search(r"\bcase\b", text):            # its patterns have brackets that close nothing
                self.doubt = True
            self.inner.append(text)
            self.unknown(s[at:self.i])
        elif s.startswith("${", at):
            self.i += 2
            text = self.closing("{", "}")
            # Quotes in it count or not, depending on where it stands; an index or a position is a sum.
            if re.search(r"[\"'`\\\[]|\$\(|:(?![-=+?])", text) or "@" in text[1:]:
                self.doubt = True
            self.unknown(s[at:self.i])
        elif s.startswith("$[", at):
            self.doubt = True
            self.i += 2
            self.unknown("$[")
        elif not quoted and s[at + 1:at + 2] in ("'", '"'):
            self.doubt = True                           # $'...' and $"..."
            self.i += 1
            self.unknown("$")
        elif found := _VARIABLE.match(s, at):
            self.i = found.end()
            self.unknown(found[0])
        else:
            self.put("$")
            self.i += 1

    def sum(self, text: str) -> None:
        """Between (( and )), one bracket of each included. A name in it can stand for a text that is run."""
        inner = text[1:-1]
        if not text.endswith(")"):
            self.doubt = True                           # two brackets by chance: bash runs what is in there
            self.inner.append(text)
        elif re.search(r"[A-Za-z_$`\[()]", inner):
            self.doubt = True

    def backtick(self, quoted: bool = False) -> None:
        end = self.i + 1
        while end < len(self.s) and self.s[end] != "`":
            end += 2 if self.s[end] == "\\" else 1
        if end >= len(self.s):
            raise _Unreadable
        self.inner.append(re.sub(r'\\([\\`$"])' if quoted else r"\\([\\`$])", r"\1", self.s[self.i + 1:end]))
        self.unknown(self.s[self.i:end + 1])
        self.i = end + 1

    def double(self) -> None:
        self.quoted()
        self.i += 1
        while True:
            if self.i >= len(self.s):
                raise _Unreadable
            c = self.s[self.i]
            if c == '"':
                self.i += 1
                return
            if c == "\\" and self.s[self.i + 1:self.i + 2] in tuple('$`"\\\n'):
                self.put("" if self.s[self.i + 1] == "\n" else self.s[self.i + 1], quoted=True)
                self.i += 2
            elif c == "$":
                self.dollar(True)
            elif c == "`":
                self.backtick(True)
            else:
                self.put(c, quoted=True)
                self.i += 1

    def documents(self) -> None:
        """The here-documents of the line that has just ended."""
        for redirection, tabs in self.waiting:
            end = redirection.target
            assert end is not None
            lines = []
            while True:
                if self.i >= len(self.s):
                    break                               # bash takes the end of the text, too
                stop = self.s.find("\n", self.i)
                line = self.s[self.i:] if stop < 0 else self.s[self.i:stop]
                self.i = len(self.s) if stop < 0 else stop + 1
                if (line.lstrip("\t") if tabs else line) == end.text:
                    break
                lines.append(line)
            text = "\n".join(lines)
            # A backslash at the end of a line joins it with the next one, before bash looks for anything in it.
            if end.plain and ("$(" in text or "`" in text or "${" in text or any(line.endswith("\\") for line in lines)):
                self.doubt = True
        self.waiting = []

    # -- all of it --------------------------------------------------------------------------------
    def run(self) -> None:
        s, n = self.s, len(self.s)
        while self.i < n:
            c = s[self.i]
            if self.word is None and not self.now.words and not self.now.redirections:
                self.start = self.i
            if c in " \t":
                self.end_word()
                self.i += 1
            elif c == "\n":
                self.end_command()
                self.i += 1
                self.documents()
            elif c == "\\":
                if s[self.i + 1:self.i + 2] == "\n":
                    # bash takes it out first, so what stands on both sides can be one thing, such as "$(" or ">>".
                    if s[self.i - 1:self.i] not in tuple(" \t\n") and s[self.i + 2:self.i + 3] not in ("", " ", "\t", "\n"):
                        self.doubt = True
                elif self.i + 1 >= n:
                    raise _Unreadable
                else:
                    self.quoted()
                    self.put(s[self.i + 1], quoted=True)
                self.i += 2
            elif c == "'":
                end = s.find("'", self.i + 1)
                if end < 0:
                    raise _Unreadable
                self.quoted()
                self.put(s[self.i + 1:end], quoted=True)
                self.i = end + 1
            elif c == '"':
                self.double()
            elif c == "$":
                self.dollar(False)
            elif c == "`":
                self.backtick()
            elif c == "#" and self.word is None:
                end = s.find("\n", self.i)
                self.i = n if end < 0 else end
            elif self.test and c in "<>()&|;" and self.word is not None and self.word.plain and self.word.text == "]]":
                self.end_word()
            elif self.test and c in "<>()&|":
                self.put(c)
                self.i += 1
            elif s.startswith(("<(", ">("), self.i):
                at = self.i
                self.i += 2
                self.inner.append(self.closing("(", ")"))
                self.unknown(s[at:self.i])
            elif found := _REDIRECTION.match(s, self.i):
                if self.word is not None and self.word.plain and self.word.text.isdigit():
                    self.word = None                    # the number of the open file
                self.end_word()
                if self.target is not None:
                    raise _Unreadable
                self.target = Redirection(found[0])
                self.now.redirections.append(self.target)
                if found[0] in ("<<", "<<-"):
                    self.waiting.append((self.target, found[0] == "<<-"))
                self.i = found.end()
            elif c in ";&|":
                two = s[self.i:self.i + 2]
                self.end_command(piped=c == "|" and two != "||")
                self.i += 2 if two in ("&&", "||", "|&", ";;", ";&") else 1
            elif c == "(":
                self.bracket()
            elif c == ")":
                self.end_command()
                self.i += 1
            elif c == "[" and self.word is None and (found := re.match(r"\[\[?(?=\s)", s[self.i:self.i + 3])):
                self.put(found[0])                      # the command of that name
                self.i += len(found[0])
            elif c in "*?[":
                self.unknown(c)
                self.i += 1
            else:
                self.put(c)
                self.i += 1
        self.end_command()
        if self.waiting:
            self.documents()

    def bracket(self) -> None:
        if self.word is not None or self.now.words:
            if self.s.startswith("()", self.i) and self.word is not None and not self.now.words:
                self.word = None                        # "f()": what follows is looked at like everything else
                self.i += 2
                return
            self.doubt = True                           # a pattern, a list, or "for (("
            self.i += 1
            text = self.closing("(", ")")
            self.inner.append(text)
            self.unknown("(" + text + ")")
        elif self.s.startswith("((", self.i):
            self.i += 1
            text = self.closing("(", ")")
            self.sum(text)
        else:
            self.i += 1


def read(command: str) -> Reading:
    reading = Reading()
    _read(command, reading, 0)
    return reading


def _read(text: str, reading: Reading, depth: int, group: Group | None = None) -> None:
    """``group``: the command that runs this text; None when it stands for itself."""
    if depth > MAX_DEPTH:
        reading.doubt = True
        return
    lexer = _Lexer(text)
    try:
        lexer.run()
    except _Unreadable:
        reading.doubt = reading.muddled = True
        return
    reading.doubt |= lexer.doubt
    reading.muddled |= lexer.doubt
    for simple in lexer.out:
        reading._count += 1
        if reading._count > MAX_PARTS:
            reading.doubt = True
            return
        reading.redirections += simple.redirections
        reading.words += simple.words
        mine = group
        if mine is None:
            mine = Group(simple.raw)
            reading.groups.append(mine)
        _follow(simple, reading, depth, mine)
    for inner in lexer.inner:
        _read(inner, reading, depth + 1, group)


def _options(words: list[Word], take_value: set[str]) -> list[Word]:
    at = 0
    while at < len(words) and words[at].text.startswith("-") and len(words[at].text) > 1:
        if words[at].text == "--":
            return words[at + 1:]
        at += 2 if words[at].text in take_value else 1
    return words[at:]


def _follow(simple: Simple, reading: Reading, depth: int, group: Group) -> None:
    """Note what this runs, and what that runs in turn."""
    words, fed = simple.words, simple.fed or any(r.op in ("<", "<<", "<<-", "<<<", "<>", "<&") for r in simple.redirections)
    while words:
        first = words[0]
        if first.plain and first.text in _KEYWORDS:
            words = words[1:]
            continue
        if first.plain and first.text in ("for", "select"):
            return                                      # a list of texts
        if first.plain and first.text == "case":
            places = [n for n, w in enumerate(words) if w.text == "in"]
            words = words[places[0] + 1:] if places else []
            continue
        if first.plain and first.text == "function":
            words = words[2:]
            continue
        if _ASSIGNMENT.fullmatch(first.text):
            reading.doubt |= _STEERING.fullmatch(first.text) is not None
            group.values.append(first.text)
            words = words[1:]
            continue
        if first.head is not None or "{}" in first.text:
            reading.doubt = True
            group.forms.append(words)
            return
        name = first.text.rsplit("/", 1)[-1]
        words = [Word(name), *words[1:]]
        group.forms.append(words)
        rest = words[1:]
        texts = [w.text for w in rest]
        known = all(w.head is None for w in rest)
        bare = re.sub(r"-?\d[\d.]*$", "", name)             # zsh5, tclsh8.6
        if name == "command" and texts[:1] in (["-v"], ["-V"]):
            group.forms.pop()                           # only asks where it is
            return
        if name in WRAPPERS:
            if len(group.forms) > MAX_WRAPPERS * (depth + 1):
                reading.doubt = True
                return
            if name == "env" and any(re.match(r"-[a-zA-Z0]*S|--s", t) for t in texts):
                reading.doubt = True
            if name == "xargs":
                reading.doubt |= any(re.match(r"-[iI]|--r", t) for t in texts)        # the words go anywhere then
            words = _options(rest, WRAPPERS[name])
            if name == "timeout":
                words = words[1:]                       # how long
            if name in ("env", "sudo", "doas"):
                while words and _ASSIGNMENT.fullmatch(words[0].text):
                    reading.doubt |= _STEERING.fullmatch(words[0].text) is not None
                    words = words[1:]
            fed = fed and name != "xargs"
            if words and name == "xargs":
                reading.words.append(Word("", "", open=True))
                words = [*words, reading.words[-1]]     # more words follow, which are not known
            continue
        if name in ("cd", "pushd"):
            to = _options(rest, set())
            if to and to[0].head is None:
                reading.folders.append(to[0].text)
            elif to:
                reading.folders.append(to[0].text)
                reading.doubt |= not re.match(r"\$(HOME|\{HOME\})(/|$)", to[0].text)
        elif name == "eval":
            if known:
                _read(" ".join(texts), reading, depth + 1, group)
            else:
                reading.doubt = True
        elif name in SHELLS or bare in SHELLS:
            reading.doubt |= name in _OTHER_SYNTAX or bare in _OTHER_SYNTAX
            _shell(rest, fed, reading, depth, group)
        elif name in (".", "source"):
            reading.doubt |= not rest or rest[0].head is not None or rest[0].text.startswith(("/dev/", "/proc/"))
        elif name in ("find", "fd", "fdfind"):
            _find(rest, reading, depth, group)
        elif name in ("export", "declare", "typeset", "readonly", "local", "set"):
            reading.doubt |= any(_STEERING.fullmatch(t) for t in texts) or (name != "set" and any(re.match(r"-\w*[in]", t) for t in texts))
        elif name in ("test", "[", "[["):
            reading.doubt |= "-v" in texts or (name == "[[" and any(_SUMS.fullmatch(t) for t in texts))
        elif name in ("read", "unset") or (name == "printf" and any(t.startswith("-v") for t in texts)):
            reading.doubt |= not known
        elif name in _RUNNERS or bare in _RUNNERS:
            reading.doubt = True
        elif _INTERPRETERS.fullmatch(name):
            script = _options(rest, _VALUE_OPTIONS)
            reading.doubt |= (any(_INLINE.fullmatch(t) for t in texts[:len(rest) - len(script) + 1]) or "-" in texts
                              or (not script and fed) or any(t.startswith("/dev/") for t in texts[:1]))
        elif name in ("awk", "gawk", "mawk", "nawk"):
            reading.doubt |= not known or any(re.search(r"system|getline|\|", t) for t in texts) or any(t.startswith("-f") for t in texts)
        elif name == "sed":
            reading.doubt |= any(re.search(r"(?:^|[\d$/;{}\s!])e(?:\s|$)|(?:^|[^A-Za-z_])s([^\\\n]).*?\1.*?\1[gpIiMm\d]*e", t[:2000], re.S) for t in texts)
        elif name == "git":
            reading.doubt |= (any(re.match(r"-c$|-c.*=|--config-env|--exec|--upload-p|--receive-p|ext::", t) for t in texts) or any("alias." in t for t in texts)
                              or any(t in ("bisect", "submodule", "filter-branch", "difftool", "mergetool", "for-each-repo", "hook", "p4", "send-email") for t in texts[:4])
                              or ("grep" in texts and any(re.match(r"-\w*O|--op", t) for t in texts)) or ("clone" in texts and any(t.startswith("-u") for t in texts))
                              or ("rebase" in texts and any(re.match(r"-\w*x|--exec", t) for t in texts)))
        elif name in ("tar", "gtar", "bsdtar"):
            reading.doubt |= any(t.startswith("--") and len(t) > 2 and not _KNOWN_TAR.fullmatch(t) or re.match(r"-?[A-Za-z]*[IF]", t) and (n == 0 or t[0] == "-" != t[1:2])
                                 for n, t in enumerate(texts))
        elif name in ("split", "sort", "make", "gmake", "rg", "zip", "rsync"):
            reading.doubt |= any(re.match({"split": r"--f", "sort": r"--co", "rg": r"--pre|--hostname-bin", "zip": r"-\w*T|--u", "rsync": r"-\w*e|--rs"}.get(name, r"--ev|-\w*E"), t)
                                 for t in texts)
        elif re.match(r"ld-linux|ld-musl|ld\.so", name):
            reading.doubt = True
        return


def _shell(rest: list[Word], fed: bool, reading: Reading, depth: int, group: Group) -> None:
    script = False
    while rest and rest[0].text[:1] in ("-", "+") and len(rest[0].text) > 1:
        option = rest[0].text
        if option == "--":
            rest = rest[1:]
            break
        script |= re.fullmatch(r"-\w*c\w*", option) is not None
        if re.fullmatch(r"-\w*[si]\w*", option) or option in ("--rcfile", "--init-file") or rest[0].head is not None:
            reading.doubt = True
        rest = rest[2 if re.fullmatch(r"[-+]\w*[oO]", option) or option in ("--rcfile", "--init-file") else 1:]
    if not rest:
        reading.doubt = True                            # it runs what comes in
    elif rest[0].head is not None or rest[0].text == "-" or rest[0].text.startswith(("/dev/", "/proc/")):
        reading.doubt = True
    elif script:
        _read(rest[0].text, reading, depth + 1, group)


def _find(rest: list[Word], reading: Reading, depth: int, group: Group) -> None:
    part: list[Word] | None = None                      # no word is in two parts, so that nesting does not multiply the work
    parts: list[list[Word]] = []
    for word in rest:
        if part is None:
            if word.text in ("-exec", "-execdir", "-ok", "-okdir", "-x", "-X", "--exec", "--exec-batch"):
                part = []
                parts.append(part)
        elif word.text in (";", "+"):
            part = None
        else:
            part.append(Word(word.text, word.head if word.head is not None else word.text[:word.text.find("{}")] if "{}" in word.text else None,
                             word.plain))
    for words in parts:
        if depth >= MAX_DEPTH:
            reading.doubt = True
            return
        reading._count += 1
        if reading._count > MAX_PARTS:
            reading.doubt = True
            return
        _follow(Simple(words), reading, depth + 1, group)


# -- patterns -----------------------------------------------------------------------------------------
def head_of(pattern: str) -> str:
    """What every text that fits begins with."""
    found = re.search(r"[*?\[]", pattern)
    return pattern[:found.start()] if found else pattern


def could_fit(pattern: str, known: str) -> bool:
    """Could a text that begins with ``known`` fit?"""
    head = head_of(pattern)
    return head.startswith(known) or (len(head) < len(pattern) and known.startswith(head))


def meet(a: str, b: str) -> bool:
    """Is there a text that fits both patterns? Says yes when it is not sure (brackets count as any one letter)."""
    a, b = (re.sub(r"\*+", "*", re.sub(r"\[[!\]]?[^\]]*\]", "?", p)) for p in (a[:1000], b[:1000]))
    row = {0}                       # places in b that go with the part of a so far
    for at, c in enumerate((*a, "")):
        todo = sorted(row)
        for j in todo:              # a star in b may stand for nothing
            if j < len(b) and b[j] == "*" and j + 1 not in row:
                row.add(j + 1)
                todo.append(j + 1)
        if c == "":
            return len(b) in row
        if c == "*":
            row = set(range(min(row), len(b) + 1)) if row else set()
            continue
        following = set()
        for j in row:
            if j < len(b):
                if b[j] == "*":
                    following.add(j)
                elif b[j] == "?" or c == "?" or b[j] == c:
                    following.add(j + 1)
        row = following
        if not row:
            return False
    return False
