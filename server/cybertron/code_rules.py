"""What the coding agent may do without asking (the Code tab, SPEC "Deviations").

``judge`` answers allow, ask or deny for one call. In this order:

1. A rule of the user that says deny: no, also for things that leave Cybertron.
2. It leaves Cybertron, or reaches outside the sandbox (``outside_reason``): a card, whatever the approval
   mode and the rules say. There is no "always allow" for it.
3. It changes a file that something runs later by itself (``runs_later``): a card as well.
4. Plan mode: editing is off, and every command is a card.
5. A rule that says ask or allow.
6. The program's approval mode, as in the chat.

``outside_reason`` recognises commands by their text, and text can be disguised. Nothing rests on it: a command
that no card was shown for runs without any network (programd's offline.py), so what it misses fails instead of
getting out. It is there so that the user is asked first, and not after a failure."""

from __future__ import annotations

import fnmatch
import glob
import re
import shlex
from dataclasses import dataclass
from typing import Any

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
_LATER = (
    ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".bash_aliases", ".profile", ".zshrc", ".zprofile", ".zshenv",
    ".inputrc", ".gitconfig", ".npmrc", ".yarnrc", ".pypirc", ".netrc", ".curlrc", ".wgetrc", ".vimrc", ".xsession", ".xsessionrc", ".xprofile",
    ".xinitrc", ".ssh/*", ".config/*", ".local/*", ".cybertron/*", ".gnupg/*", ".docker/*", ".cargo/*", ".pip/*", ".mozilla/*")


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
        return outside_reason(inner, depth + 1)
    if name not in _ADMIN and depth < 3:
        for part in _started(words):
            reason = _segment_reason(part, depth + 1)
            if reason:
                return reason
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


def outside_reason(command: str, depth: int = 0) -> str:
    """Why this command leaves Cybertron or the sandbox, in words for the card; "" when nothing says so."""
    if _URL.search(command):
        return "The command opens a network connection."
    for segment in _all_segments(command):
        reason = _segment_reason(segment, depth)
        if reason:
            return reason
    return ""


def runs_later(path: str) -> bool:
    """``path``: below the home folder. Start files of the shell, settings of tools, hooks of git."""
    path = path.casefold()          # harmless where names differ by case, and right where they do not
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in _LATER) or "/.git/" in "/" + path + "/"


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


def _spellings(segment: str, depth: int = 0) -> tuple[str, ...]:
    """Other ways to write the same command, so that "(rm x)", "A=1 rm x", "/bin/rm x" and "sh -c 'rm x'" are "rm x"."""
    words = _core(segment)
    if not words:
        return ()
    found = (" ".join(words), " ".join(_without_options(words)))
    if "xargs" in _words(segment):
        found += tuple(text + " " for text in found)        # more words follow, which are not known: "rm *" has to fit
    if depth < 3:
        for part in _all_segments(_inner(words) or ""):
            found += (part, *_spellings(part, depth + 1))
        for part in _started(words):
            found += _spellings(part, depth + 1)
    return found


def _part_effect(rules: list[dict], part: str) -> str:
    """As _last, but a rule that says deny or ask also counts for the other spellings. One that says allow does not:
    they would allow more than it says."""
    found, others = "", (part, *_spellings(part))
    for rule in rules:
        if rule["action"] in ("shell", "*") and matches(rule["pattern"], (part,) if rule["effect"] == "allow" else others):
            found = rule["effect"]
    return found


def command_effect(rules: list[dict], command: str) -> str:
    """Every part of a command line is looked at by itself, so that "npm *" does not allow "npm test && rm -rf ."."""
    command = command.strip()
    parts = segments(command) or [command]
    effects = [_part_effect(rules, part) for part in parts]
    others = list(set(_all_segments(command)) - set(parts))
    strict = [_part_effect(rules, part) for part in others]
    whole = _last(rules, "shell", (command,))
    if "deny" in (*effects, *strict, whole):
        return "deny"
    if "ask" in (*effects, *strict, whole):
        # Only a rule for exactly this command, which comes after everything that says to ask, counts more.
        for n, rule in enumerate(rules):
            if rule["action"] in ("shell", "*") and rule["effect"] == "allow" and rule["pattern"] == exact(command):
                later = rules[n + 1:]
                if "ask" not in [_last(later, "shell", (command,)), *(_part_effect(later, part) for part in (*parts, *others))]:
                    return "allow"
        return "ask"
    if _last([r for r in rules if r["pattern"] in (exact(command), "*")], "shell", (command,)) == "allow" == whole:
        return "allow"
    return "allow" if all(e == "allow" for e in effects) and not _SUBSTITUTION.search(command) else ""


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


def judge(tool: str, *, rules: list[dict], ask_mode: bool, plan: bool = False, path: str = "", folder: str = "",
          command: str = "", network: bool = False, can_cut: bool = True) -> Verdict:
    if tool in READ_TOOLS:
        effect = _last(rules, "read", path_forms(path, folder))
        return _by_rule(effect or "allow", effect)
    if tool in EDIT_TOOLS:
        effect = _last(rules, "edit", path_forms(path, folder))
        if effect == "deny" or plan:
            return Verdict("deny")
        if runs_later(path):
            return Verdict("ask", LATER_REASON)
    elif tool == COMMAND:
        effect = command_effect(rules, command)
        if effect == "deny":
            return Verdict("deny")
        outside = outside_reason(command) or (NETWORK_REASON if network else "" if can_cut else NO_CUT_REASON)
        if outside:
            return Verdict("ask", outside, outside=True)
        if plan:
            return Verdict("ask", PLAN_REASON)
    else:
        return Verdict("allow")
    return _by_rule(effect or ("ask" if ask_mode else "allow"), effect)


def _by_rule(result: str, rule: str) -> Verdict:
    """"Always allow" adds a rule that counts less than the user's own, so it cannot answer a question of theirs."""
    return Verdict(result, RULE_REASON if rule == "ask" else "", always=rule != "ask")
