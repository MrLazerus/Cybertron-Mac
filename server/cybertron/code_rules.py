"""What the coding agent may do without asking (the Code tab, SPEC "Deviations").

``judge`` answers allow, ask or deny for one call. In this order:

1. A rule of the user that says deny: no, also for things that leave Cybertron.
2. It leaves Cybertron, or reaches outside the sandbox (``outside_reason``): a card, whatever the approval
   mode and the rules say. There is no "always allow" for it.
3. It changes a file that something runs later by itself (``runs_later``), touches files with passwords and keys
   (``private``), or is a command that has to change files outside the project folder: a card as well.
4. Plan mode: editing is off, and every command is a card.
5. A command names a file that a rule about files says deny or ask for, or there is such a rule about commands and the
   command cannot be read for certain (code_shell.py): a card.
6. A rule that says ask or allow.
7. The program's approval mode, as in the chat.

``outside_reason`` recognises commands by their text, and text can be disguised. Nothing rests on it: a command
that no card was shown for runs without any network (programd's offline.py), so what it misses fails instead of
getting out. It is there so that the user is asked first, and not after a failure."""

from __future__ import annotations

import fnmatch
import glob
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Any

from cybertron_common.code_paths import PRIVATE, private, runs_later

from .code_shell import Group, Reading, Word, could_fit, head_of, meet, read

ACTIONS = ("read", "edit", "shell", "*")
EFFECTS = ("allow", "ask", "deny")
MAX_RULES = 100
MAX_PATTERN = 1000

READ_TOOLS = ("read_file", "list_files", "find_files", "search")
EDIT_TOOLS = ("edit_file", "write_file")
COMMAND = "run_command"

NETWORK_REASON = "This command asked for network access, so it can send things out of Cybertron or bring things in."
NO_CUT_REASON = ("Commands cannot be cut off from the network on this system, so this one could send things out of Cybertron.")
LATER_REASON = "This file is run or read by other tools later, so a change to it has effects outside this session."
RULE_REASON = "One of your rules for the Code tab says to ask about this. You can change it there, under Rules."
PRIVATE_REASON = "This is about files with passwords, keys or logins. What is read there goes to the model."
HOME_REASON = ("The project folder of this session is the home folder itself, or one with settings of other tools. So this command could change files "
               "that run later by themselves. With a project folder of its own it would not have to ask.")
WIDE_REASON = "This command may change files outside the project folder, anywhere in the home folder."
FILE_RULE_REASON = "One of your rules is about files, and this command names such a file, or could reach one."
UNCLEAR_REASON = "You have rules about commands, and it cannot be told for certain what this one runs."
UNSEEN_REASON = "The name of this file has characters in it that cannot be seen, so it may not be the file it looks like."
PLAN_REASON = "The session is in plan mode, and a command can change files."

# First word of a command -> what it does. For those with sub-commands: only the listed ones.
_ALWAYS = {
    "curl": "talks to a server", "wget": "talks to a server", "http": "talks to a server", "https": "talks to a server",
    "ssh": "connects to another computer", "scp": "copies to or from another computer", "sftp": "copies to or from another computer",
    "rsync": "can copy to another computer", "nc": "opens a network connection", "ncat": "opens a network connection",
    "netcat": "opens a network connection", "telnet": "opens a network connection", "ftp": "opens a network connection",
    "socat": "opens a network connection", "ping": "contacts another computer", "dig": "contacts a name server",
    "nslookup": "contacts a name server", "host": "contacts a name server", "gh": "works with GitHub", "glab": "works with GitLab",
    "hub": "works with GitHub", "mail": "sends mail", "mailx": "sends mail", "sendmail": "sends mail", "mutt": "sends mail",
    "aws": "works with a cloud service", "gcloud": "works with a cloud service", "az": "works with a cloud service",
    "gsutil": "works with a cloud service", "rclone": "copies to or from a cloud service", "kubectl": "controls a cluster",
    "helm": "controls a cluster", "terraform": "changes cloud services", "vercel": "publishes", "netlify": "publishes",
    "flyctl": "publishes", "fly": "publishes", "heroku": "publishes", "wrangler": "publishes", "firebase": "publishes",
    "twine": "publishes a package", "npx": "can download and run a package", "bunx": "can download and run a package",
    "uvx": "can download and run a package", "pipx": "downloads packages",
    "apt": "installs software", "apt-get": "installs software", "aptitude": "installs software", "snap": "installs software",
    "flatpak": "installs software", "brew": "installs software", "dpkg": "installs software",
    "sudo": "acts as the administrator", "su": "acts as another user", "doas": "acts as the administrator",
    "pkexec": "acts as the administrator", "systemctl": "controls services", "crontab": "starts things later", "at": "starts things later",
    "docker": "works with containers outside the sandbox", "podman": "works with containers outside the sandbox",
    "docker-compose": "works with containers outside the sandbox", "xdg-open": "opens something on the desktop",
    "ssh-copy-id": "connects to another computer", "ssh-keyscan": "connects to another computer", "svn": "talks to a server",
}
_INSTALL = "downloads packages"
_SUB = {
    "git": {"push": "sends commits to another server", "fetch": "talks to another server", "pull": "talks to another server",
            "clone": "downloads a repository", "ls-remote": "talks to another server", "send-email": "sends mail",
            "submodule": "can download other repositories", "lfs": "can talk to another server", "svn": "talks to another server",
            "p4": "talks to another server", "request-pull": "talks to another server", "send-pack": "sends commits to another server",
            "fetch-pack": "talks to another server"},
    "npm": {k: _INSTALL for k in ("install", "i", "ci", "add", "update", "up", "upgrade", "audit", "exec", "x", "create", "init", "view", "info", "outdated")}
    | {k: "publishes or changes something at the package registry" for k in ("publish", "unpublish", "deprecate", "dist-tag", "owner", "access", "login", "adduser", "token")},
    "pip": {"install": _INSTALL, "download": _INSTALL, "wheel": _INSTALL, "index": _INSTALL},
    "uv": {"add": _INSTALL, "sync": _INSTALL, "pip": _INSTALL, "lock": _INSTALL, "tool": _INSTALL, "publish": "publishes a package"},
    "poetry": {"install": _INSTALL, "add": _INSTALL, "update": _INSTALL, "lock": _INSTALL, "publish": "publishes a package"},
    "cargo": {"install": _INSTALL, "add": _INSTALL, "update": _INSTALL, "fetch": _INSTALL, "search": "talks to the package registry",
              "publish": "publishes a package", "yank": "changes a published package", "login": "talks to the package registry"},
    "go": {"get": _INSTALL, "install": _INSTALL, "mod": "can download packages"},
    "gem": {"install": _INSTALL, "update": _INSTALL, "push": "publishes a package", "fetch": _INSTALL},
    "bundle": {"install": _INSTALL, "update": _INSTALL, "add": _INSTALL},
    "composer": {"install": _INSTALL, "update": _INSTALL, "require": _INSTALL},
    "dotnet": {"restore": _INSTALL, "add": _INSTALL, "nuget": "works with the package registry", "publish": "publishes"},
}
_SUB["pip3"] = _SUB["pip"]
_SUB["pnpm"] = _SUB["bun"] = _SUB["npm"] | {"dlx": "can download and run a package"}
_SUB["yarn"] = _SUB["pnpm"] | {"": _INSTALL}
# Words in front of the real command, and options of git that take a value.
_KEYWORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "(", "coproc"}
_WRAPPERS = {           # commands that run another one -> their options that take a value
    "env": {"-u", "--unset", "-C", "--chdir"}, "timeout": {"-s", "--signal", "-k", "--kill-after"}, "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "--class", "--classdata"}, "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "xargs": {"-I", "-n", "-P", "-L", "-d", "-a", "-s", "-E", "--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars"},
    "time": {"-f", "-o", "--format", "--output"}, "exec": {"-a"}, "command": set(), "nohup": set(), "builtin": set(), "setsid": set()}
_ADMIN = {"sudo", "doas"}
_ADMIN_VALUE = {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "--user", "--group", "--host", "--prompt", "--chdir"}
_REDIRECTION = re.compile(r"(?:\d*|&)(?:<<<|>>|>\||<>|>&|<&|<<-?|>|<)(.*)", re.S)
_TAKES_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--prefix", "--cwd", "--project", "--manifest-path", "-m"}
_SPLIT = re.compile(r"\|\||&&|\|&|[;|&\n]|\$\(|`|<\(|>\(")
_SUBSTITUTION = re.compile(r"\$\(|`|<\(|>\(")
_URL = re.compile(r"/dev/(?:tcp|udp)/")


def segments(command: str) -> list[str]:
    """The single commands of a command line, roughly: also those in pipes and substitutions."""
    return [part.strip() for part in _SPLIT.split(command) if part.strip()]


def _all_segments(command: str) -> list[str]:
    """Also as if every line that ends with a backslash went on. Whether it does depends on quotes and comments, so this
    is for what makes the answer stricter, never for allowing something."""
    joined = command.replace("\\\n", "")
    return segments(command) + (segments(joined) if joined != command else [])


def _words(segment: str) -> list[str]:
    for text in (segment, segment.rstrip("\\")):        # "find -exec x \\;" has been split at the semicolon
        try:
            return shlex.split(text, comments=False)
        except ValueError:          # an open quote: the split was inside a text
            pass
    if re.match(r"""[^'"]*\s['"]""", segment):        # opened here: "sh -c 'rm x; ls'" has been split at the semicolon
        for quote in "'\"":
            try:
                return shlex.split(segment + quote, comments=False)
            except ValueError:
                pass
    return segment.replace('"', " ").replace("'", " ").split()


def _after_options(words: list[str], take_value: set[str]) -> list[str]:
    while words and words[0].startswith("-"):
        words = words[2 if words[0] in take_value else 1:]
    return words


def _core(segment: str) -> list[str]:
    """The words of the real command: without brackets, keywords, assignments, redirections and wrappers in front of it,
    and its name without a folder."""
    words = _words(segment.strip("(){} \t"))
    while words:
        first = words[0].lstrip("({")
        name = first.rsplit("/", 1)[-1]
        redirection = _REDIRECTION.fullmatch(first)
        if redirection:
            words = words[1 if redirection[1] else 2:]
        elif first == "case" and "in" in words:
            words = words[words.index("in") + 1:]
        elif first == "function":
            words = words[2:]
        elif name == "command" and words[1:2] and words[1] in ("-v", "-V"):
            return [name, *words[1:]]               # only asks where it is
        elif name in _WRAPPERS:
            words = _after_options(words[1:], _WRAPPERS[name])
            if name == "timeout":
                words = words[1:]                   # how long
        elif (not first or first in _KEYWORDS or first.startswith("-") or first.endswith(")")      # "a)" of a case, "f()"
              or re.fullmatch(r"[A-Za-z_]\w*\+?=.*|\d+", first, re.S)):
            words = words[1:]
        else:
            return [name, *words[1:]]
    return []


def _inner(words: list[str]) -> str | None:
    """What a shell is given to run; None when it is no such command."""
    if not words or words[0] not in ("bash", "sh", "zsh", "dash", "ksh", "eval"):
        return None
    if words[0] == "eval":
        return " ".join(words[1:])
    rest, text = words[1:], False
    while rest and rest[0][:1] in ("-", "+") and len(rest[0]) > 1:
        option = rest[0]
        text |= re.fullmatch(r"-\w*c\w*", option) is not None
        rest = rest[2 if re.fullmatch(r"[-+]\w*[oO]", option) or option in ("--rcfile", "--init-file") else 1:]
    return rest[0] if text and rest else ""


def _started(words: list[str]) -> list[str]:
    """The commands that ``find -exec`` and ``sudo`` run."""
    if words[0] in _ADMIN:
        rest = _after_options(words[1:], _ADMIN_VALUE)
        return [shlex.join(rest)] if rest else []
    found = []
    if words[0] in ("find", "fd", "fdfind"):
        part: list[str] | None = None       # no word is in two parts, so that nesting does not multiply the work
        for word in words[1:]:
            if part is None:
                part = [] if word in ("-exec", "-execdir", "-ok", "-okdir", "-x", "--exec") else None
            elif word in (";", "+", "\\"):
                found.append(shlex.join(part))
                part = None
            else:
                part.append(word)
        found.append(shlex.join(part or []))
    return [text for text in found if text]


def _without_options(words: list[str]) -> list[str]:
    """``git -C sub commit`` is ``git commit``, for those with sub-commands."""
    return [words[0], *_after_options(words[1:], _TAKES_VALUE)] if words[0] in _SUB else words


def _segment_reason(segment: str, depth: int = 0) -> str:
    words = _core(segment)
    if not words:
        return ""
    name, rest = words[0], words[1:]
    inner = _inner(words) if depth < 3 else None
    if inner is not None:
        return outside_reason(inner, depth=depth + 1)
    if name not in _ADMIN and depth < 3:
        for part in _started(words):
            reason = _segment_reason(part, depth + 1)
            if reason:
                return reason
    return _words_reason(name, rest)


def _words_reason(name: str, rest: list[str]) -> str:
    if re.fullmatch(r"python[\d.]*", name) and rest[:1] == ["-m"] and rest[1:2] and rest[1] in ("pip", "twine"):
        name, rest = rest[1], rest[2:]
    if name in _ALWAYS:
        return "%s %s." % (name, _ALWAYS[name])
    if name in _SUB:
        skip = False
        sub = ""
        for word in rest:
            if skip:
                skip = False
            elif word in _TAKES_VALUE:
                skip = True
            elif not word.startswith("-"):
                sub = word
                break
        what = _SUB[name].get(sub)
        if name == "git" and sub == "remote" and "update" in rest:
            what = "talks to another server"
        if what:
            return "%s %s." % ((name + " " + sub).strip(), what)
    return ""


def outside_reason(command: str, reading: Reading | None = None, depth: int = 0) -> str:
    """Why this command leaves Cybertron or the sandbox, in words for the card; "" when nothing says so."""
    if depth == 0:
        reading = reading or read(command)
        for group in reading.groups:
            for form in group.forms:
                reason = _words_reason(form[0].text, [w.text for w in form[1:]])
                if reason:
                    return reason
    if _URL.search(command):
        return "The command opens a network connection."
    if depth == 0 and not reading.muddled:
        return ""                       # every single command is known. Below, texts in quotes would be taken for commands
    for segment in _all_segments(command):
        reason = _segment_reason(segment, depth)
        if reason:
            return reason
    return ""


# -- rules ----------------------------------------------------------------------------------------
def clean(raw: Any) -> list[dict]:
    """The user's rules from a request. ValueError says what is wrong."""
    if not isinstance(raw, list):
        raise ValueError("rules must be a list")
    if len(raw) > MAX_RULES:
        raise ValueError("There can be at most %d rules" % MAX_RULES)
    out = []
    for n, item in enumerate(raw, 1):
        if not isinstance(item, dict) or item.get("action") not in ACTIONS or item.get("effect") not in EFFECTS:
            raise ValueError("Rule %d needs an action (%s) and an effect (%s)" % (n, ", ".join(ACTIONS), ", ".join(EFFECTS)))
        pattern = item.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > MAX_PATTERN or "\x00" in pattern:
            raise ValueError("Rule %d needs a pattern (* stands for anything)" % n)
        out.append({"action": item["action"], "pattern": pattern.strip(), "effect": item["effect"]})
    return out


def matches(pattern: str, forms: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(form, pattern) for form in forms)


def _last(rules: list[dict], action: str, forms: tuple[str, ...]) -> str:
    found = ""
    for rule in rules:
        if rule["action"] in (action, "*") and matches(rule["pattern"], forms):
            found = rule["effect"]
    return found


def exact(command: str) -> str:
    """The pattern that stands for this command and no other."""
    return glob.escape(command.strip())


# -- commands -----------------------------------------------------------------------------------------
# They only print their words, or look at names: "echo rm x" removes nothing.
_ONLY_TEXT = frozenset(("echo", "printf", "grep", "egrep", "fgrep", "ls", "cat", "head", "tail", "wc", "cd", "mkdir", "touch"))
_INSIDE_WORD = re.compile(r"[\s=,(!;&|\"']+")
_MAX_LOOKS = 4000               # at the rest of a command, from each word on


def _strict(rules: list[dict], *actions: str) -> list[dict]:
    return [r for r in rules if r["effect"] != "allow" and r["action"] in (*actions, "*")]


def _texts(form: list[Word]) -> tuple[list[str], list[str]]:
    """(ways to write this command, what such a text begins with at least when not all of it is known)"""
    known, begins = [], []
    plain = form
    if form[0].text in _SUB:
        rest = _after_options([w.text for w in form[1:]], _TAKES_VALUE)
        plain = [form[0], *form[len(form) - len(rest):]] if rest else form[:1]
    for words in (form, plain):
        known.append(" ".join(w.text for w in words))
        at = next((n for n, w in enumerate(words) if w.head is not None), None)
        if at is not None:
            begins.append(" ".join([*(w.text for w in words[:at]), words[at].head or ""]))
    return known, begins


def _pieces(word: str, after: str = "") -> list[str]:
    """What could be a command in this word: from each place on where one could begin, to its end and to the next such place."""
    out = []
    for n, found in enumerate(_INSIDE_WORD.finditer(word[:5000])):
        if n >= 20:
            break
        rest = word[found.end():]
        first, gap, more = rest.partition(" ")
        rest = first.rsplit("/", 1)[-1] + gap + more
        out += [rest, rest + after, re.split(r"[=,(!;&|\n\"')]", rest, maxsplit=1)[0].strip()]
    return [text for text in out if text]


def _inside(rules: list[dict], form: list[Word]) -> bool:
    """Is there, further on in a command, something that a strict rule is about? "foo rm x" may run "rm x"."""
    if form[0].text in _ONLY_TEXT:
        return False
    texts, skip = [], False
    for n, word in enumerate(form[1:301], 1):
        if not skip and not (form[0].text == "git" and word.text.startswith("--message=")):
            texts.append(" ".join([word.text.rsplit("/", 1)[-1], *(w.text for w in form[n + 1:n + 20])]))
            texts += _pieces(word.text, "".join(" " + w.text for w in form[n + 1:n + 20]))
        skip = form[0].text == "git" and word.text in ("-m", "--message", "-am")
    return any(matches(rule["pattern"], tuple(texts)) for rule in rules)


def _group_effect(rules: list[dict], strict: list[dict], group: Group, looks: list[int]) -> str:
    """The last rule that fits counts. One that says allow has to fit the command as it is written; one that says
    deny or ask also counts for what it is known to run, however that is written. What only might fit is a card."""
    known, begins = [group.raw], []
    for form in group.forms:
        more = _texts(form)
        known += more[0]
        begins += more[1]
    found = ""
    for rule in rules:
        if rule["action"] in ("shell", "*") and matches(rule["pattern"], (group.raw,) if rule["effect"] == "allow" else tuple(known)):
            found = rule["effect"]
    if found == "deny" or not strict:
        return found
    if any(could_fit(rule["pattern"], text) for rule in strict for text in begins):
        return "ask"
    values = tuple(piece for value in group.values[:50] for piece in _pieces(value))
    if values and any(matches(rule["pattern"], values) for rule in strict):
        return "ask"
    for form in group.forms:
        looks[0] -= len(form)
        if looks[0] < 0 or _inside(strict, form):
            return "ask"
    return found


def _said_last(rules: list[dict], command: str) -> bool:
    """A rule for exactly this command, behind everything that says ask or deny: then the user has decided about it."""
    last = max((n for n, r in enumerate(rules) if r["effect"] != "allow"), default=-1)
    return any(r["action"] in ("shell", "*") and r["effect"] == "allow" and r["pattern"] == exact(command) for r in rules[last + 1:])


def command_effect(rules: list[dict], command: str, reading: Reading | None = None) -> str:
    """Every part of a command line is looked at by itself, so that "npm *" does not allow "npm test && rm -rf .". When
    there is a rule that says deny or ask, what cannot be read for certain is a card."""
    command = command.strip()
    reading = reading or read(command)
    strict = _strict(rules, "shell")
    looks = [_MAX_LOOKS]
    effects = [_group_effect(rules, strict, group, looks) for group in reading.groups]
    whole = _last(rules, "shell", (command,))
    if "deny" in (*effects, whole):
        return "deny"
    if _said_last(rules, command):
        return "allow"
    if "ask" in (*effects, whole) or (strict and reading.doubt):
        return "ask"
    if _last([r for r in rules if r["pattern"] in (exact(command), "*")], "shell", (command,)) == "allow" == whole:
        return "allow"
    return "allow" if effects and all(e == "allow" for e in effects) and not reading.doubt else ""


# -- files that commands name ---------------------------------------------------------------------------
# They go through whole folders, so that the files they touch are not named.
_WHOLE_FOLDERS = frozenset(("rg", "ag", "ack", "tar", "zip", "7z", "rsync", "mv"))
_RECURSIVE = frozenset(("grep", "egrep", "fgrep", "cp", "rm", "diff", "chmod", "chown", "chgrp"))
_PIECES = re.compile(r"""[^\s"'`=,;:()<>|&{}]+""")
_HOME = re.compile(r"^(?:~|\$HOME|\$\{HOME\})(?=/|$)")
_SECRET_FOLDERS = ("/etc/cybertron", "/run/cybertron-env")       # the second one: the secrets of resources


def _resolve(text: str, folder: str, home: str) -> str:
    """Where a path in a command leads, from the home folder on; absolute when that is outside. Links are not known here."""
    text = _HOME.sub(lambda _: home, text)
    path = posixpath.normpath(posixpath.join(home, folder, text))
    return posixpath.relpath(path, home) if path == home or path.startswith(home + "/") else path


def _named(reading: Reading, folder: str, home: str) -> list[str]:
    """Every path that a word of the command could be, for each folder it may be seen from."""
    places = [folder]
    for to in reading.folders[:10]:
        places += [_resolve(to, place, home) for place in places[:8]]
    found: dict[str, None] = {}
    for word in [*reading.words, *(r.target for r in reading.redirections if r.target and r.op not in ("<<", "<<-", "<<<"))]:
        for piece in [word.text, *_PIECES.findall(word.text)][:200]:
            for text in {piece, piece.lstrip("@"), piece[2:] if re.match(r"-\w", piece) else piece}:
                if text and len(text) < 1000:
                    for place in dict.fromkeys(places):
                        found[_resolve(text, place, home)] = None
        if len(found) > 20000:
            break
    return list(found)


def _goes_through_folders(reading: Reading) -> bool:
    for group in reading.groups:
        for form in group.forms:
            name, options = form[0].text, [w.text for w in form[1:] if w.text.startswith("-")]
            if (name in _WHOLE_FOLDERS or (name in _RECURSIVE and any(re.match(r"-\w*[rRa]|--(recursive|archive)", o) for o in options))
                    or (name in ("find", "fd", "fdfind") and any(o in ("-exec", "-execdir", "-delete", "-ok", "-x", "-X") for o in options))):
                return True
    return False


def _file_rule_fits(rules: list[dict], reading: Reading, named: list[str], folder: str) -> bool:
    """Does the command name a file, or a folder with files, that a rule about reading or changing says deny or ask for?"""
    strict = _strict(rules, "read", "edit")
    if not strict:
        return False
    targets = [r.target for r in reading.redirections if r.target and r.op not in ("<<", "<<-", "<<<")]
    if reading.doubt or any(w.open for w in (*reading.words, *targets)) or _goes_through_folders(reading):
        return True
    for path in named:
        open_ended = re.search(r"[*?\[]", path) is not None
        if not open_ended and any(_last(rules, action, path_forms(path, folder)) in ("ask", "deny") for action in ("read", "edit")):
            return True
        for form in path_forms(path, folder):
            if form != "." and any(head_of(r["pattern"]).startswith(form + "/") or (open_ended and meet(r["pattern"], form)) for r in strict):
                return True
    return False


def _names_private(named: list[str]) -> bool:
    for path in named:
        if private(path) or any(path == folder or path.startswith(folder + "/") for folder in _SECRET_FOLDERS):
            return True
        # A star does not stand for the dot that hides a file, except where it is written.
        if re.search(r"[*?\[]", path) and path.startswith((".", "/etc", "/run")):
            if any(meet(place + end, path) for place in (*PRIVATE, *_SECRET_FOLDERS) for end in ("", "/*")):
                return True
    return False


_OWN_PLACES = re.compile(r"/dev/(?!shm(?:/|$))|(?:/[^/]+)*/cybertron-code-[^/]+/")      # $TMPDIR of a command without network (programd's code.py)


@dataclass(frozen=True)
class Writes:
    """Where the redirections of a command go."""
    effect: str = "allow"       # of the rules about changing files, when there is anything to write
    later: bool = False         # a file that runs later, or one with passwords
    outside: bool = False       # not below the project folder
    nowhere: bool = False       # not below the home folder either: a command without network cannot write there at all


def _writes(rules: list[dict], reading: Reading, folder: str, home: str) -> Writes:
    effect, later, outside, nowhere = "allow", False, False, False
    for redirection in reading.redirections:
        if not redirection.writes:
            continue
        target = redirection.target
        text = target.text if target else ""
        if target is None or (target.head is not None and not _HOME.match(text)):
            effect = effect if effect in ("ask", "deny") else "ask" if _strict(rules, "edit") else ""
            continue
        for place in dict.fromkeys([folder, *(_resolve(to, folder, home) for to in reading.folders[:10])]):
            path = _resolve(text, place, home)
            one = _last(rules, "edit", path_forms(path, folder))
            effect = "deny" if "deny" in (one, effect) else "ask" if "ask" in (one, effect) else "" if "" in (one, effect) else "allow"
            later |= runs_later(path) or private(path)
            if not _OWN_PLACES.match(path):
                nowhere |= path.startswith("/")
                outside |= path.startswith("/") or not (folder in ("", ".") or path.startswith(folder + "/"))
    return Writes(effect, later, outside, nowhere)


def unsafe_folder(folder: str) -> bool:
    """The home folder itself, or one that holds what runs later: a command could then change that."""
    return folder in ("", ".") or private(folder) or runs_later(folder) or runs_later(folder + "/x")


def path_forms(path: str, folder: str) -> tuple[str, ...]:
    """A path below the home folder, as rules may name it: from the home folder, and from the session's."""
    inside = folder not in ("", ".") and path.startswith(folder + "/")
    return (path, path[len(folder) + 1:]) if inside else (path,)


def read_rules(rules: list[dict]) -> list[list]:
    """For searches: what programd leaves out (code.py, _hidden). Also what needs a card: nobody is asked about
    each file a search comes across."""
    found = [[r["pattern"], r["effect"] != "allow"] for r in rules if r["action"] in ("read", "*")]
    return found if any(hide for _, hide in found) else []


@dataclass(frozen=True)
class Verdict:
    effect: str                 # allow | ask | deny
    reason: str = ""            # for the card
    outside: bool = False       # leaves Cybertron: runs with the network once approved, and never "always"
    always: bool = False        # may the card offer "Always allow"?
    wide: bool = False          # once approved, the command may change files in the whole home folder
    private: bool = False       # once approved, it may read files with passwords and keys
    whole: bool = False         # the card has to show all of what is written
    nowhere: bool = False       # a file of the command is where it could not write, also when approved


def judge(tool: str, *, rules: list[dict], ask_mode: bool, plan: bool = False, path: str = "", folder: str = "",
          command: str = "", network: bool = False, can_cut: bool = True, wide: bool = False, home: str = "") -> Verdict:
    if tool in READ_TOOLS:
        effect = _last(rules, "read", path_forms(path, folder))
        if effect != "deny" and private(path):
            return Verdict("ask", PRIVATE_REASON, private=True)
        return _by_rule(effect or "allow", effect)
    if tool in EDIT_TOOLS:
        effect = _last(rules, "edit", path_forms(path, folder))
        if effect == "deny" or plan:
            return Verdict("deny")
        if runs_later(path) or private(path):
            return Verdict("ask", LATER_REASON, whole=True)
    elif tool == COMMAND:
        return _judge_command(rules, command, ask_mode, plan, folder or ".", network, can_cut, wide, home or "/home/program")
    else:
        return Verdict("allow")
    return _by_rule(effect or ("ask" if ask_mode else "allow"), effect)


def _judge_command(rules: list[dict], command: str, ask_mode: bool, plan: bool, folder: str, network: bool, can_cut: bool, wide: bool,
                   home: str) -> Verdict:
    reading = read(command)
    effect = command_effect(rules, command, reading)
    writes = _writes(rules, reading, folder, home)
    if "deny" in (effect, writes.effect):
        return Verdict("deny")
    outside = outside_reason(command, reading) or (NETWORK_REASON if network else "" if can_cut else NO_CUT_REASON)
    named = _named(reading, folder, home)
    secret = _names_private(named)
    if outside:
        return Verdict("ask", (outside + " " + PRIVATE_REASON) if secret else outside, outside=True, private=secret)
    if writes.nowhere:
        return Verdict("deny", nowhere=True)
    if secret or writes.later or writes.outside or wide or unsafe_folder(folder):
        reason = (PRIVATE_REASON if secret else LATER_REASON if writes.later else HOME_REASON if unsafe_folder(folder) else WIDE_REASON)
        return Verdict("ask", reason, private=secret, wide=writes.later or writes.outside or wide or unsafe_folder(folder))
    if plan:
        return Verdict("ask", PLAN_REASON)
    decided = _said_last(rules, command.strip())
    if not decided:
        if writes.effect == "ask" or _file_rule_fits(rules, reading, named, folder):
            return Verdict("ask", FILE_RULE_REASON)
        if effect == "ask":
            return Verdict("ask", UNCLEAR_REASON if reading.doubt else RULE_REASON)
        if effect == "allow" and writes.effect != "allow" and not any(r["pattern"] == exact(command) for r in rules):
            effect = ""             # the rule is about the command, not about the file it writes to
    return _by_rule(effect or ("ask" if ask_mode else "allow"), effect)


def _by_rule(result: str, rule: str) -> Verdict:
    """"Always allow" adds a rule that counts less than the user's own, so it cannot answer a question of theirs."""
    return Verdict(result, RULE_REASON if rule == "ask" else "", always=rule != "ask")
