"""From a sentence to a fixed check, and back to words (SPEC section 13.4).

``compile_rule`` only accepts a sentence when every word of it is accounted for. A sentence that is understood by half
is not turned into half a check: it is "guidance only", and the page says so. No model takes part in this.

The preview is written from the check, never from the sentence, so it shows what will really be enforced.
"""

from __future__ import annotations

import re
from typing import Any

BLOCK, ASK = "block", "ask"
MAX_SENTENCE = 300
MAX_ITEMS = 20

_FILLER = re.compile(r"^(?:please|programs?|the programs?|you|cybertron)\s+", re.I)
_NEVER = re.compile(
    r"^(?:(?:(?:programs?|you|they)\s+)?(?:must|may|should|can|are)?\s*(?:never|not allowed to|not)|never ever|do not|don't|dont|mustn't|"
    r"can't|cannot|no program (?:may|can|must|should))\s+(?:ever\s+)?", re.I)
_ASKS = re.compile(
    r"^(?:always\s+)?(?:ask|check with)(?:\s+me)?(?:\s+first)?(?:\s+for (?:my )?(?:ok|okay|approval|permission))?\s+before\s+"
    r"(?:you\s+|they\s+|a program\s+|any program\s+)?|^(?:always\s+)?(?:get|wait for)\s+my\s+(?:ok|okay|approval|permission)\s+before\s+(?:you\s+)?",
    re.I)
_ONLY = re.compile(r"^(?:(?:programs?|you|they)\s+)?(?:may\s+|must\s+|can\s+|should\s+)?only\s+", re.I)
_UNLESS = re.compile(r"\s+(?:without (?:asking(?: me)?(?: first)?|my (?:ok|okay|approval|permission))|unless i (?:say so|approve(?: it)?|allow it|agree)|"
                     r"(?:before|until) (?:asking me|i (?:approve|agree|say so)))$", re.I)

_VERBS: dict[str, tuple[str, ...]] = {
    "delete": ("delete",), "remove": ("delete",), "erase": ("delete",), "wipe": ("delete",), "trash": ("delete",),
    "change": ("change",), "modify": ("change",), "edit": ("change",), "write": ("change",), "write to": ("change",), "overwrite": ("change",),
    "save": ("change",), "create": ("change",), "alter": ("change",), "rename": ("change", "delete"), "move": ("change", "delete"),
    "read": ("read",), "look at": ("read",), "look into": ("read",), "touch": ("read", "change", "delete"), "access": ("read", "change", "delete"),
}
_BASE = {verb: verb for verb in _VERBS}
_BASE.update({
    "deleting": "delete", "removing": "remove", "erasing": "erase", "wiping": "wipe", "trashing": "trash", "changing": "change",
    "modifying": "modify", "editing": "edit", "writing": "write", "writing to": "write to", "overwriting": "overwrite", "saving": "save",
    "creating": "create", "altering": "alter", "renaming": "rename", "moving": "move", "reading": "read", "looking at": "look at",
    "looking into": "look into", "touching": "touch", "accessing": "access"})
_VERB = "(?:%s)" % "|".join(sorted(map(re.escape, _BASE), key=len, reverse=True))
_THING = (r"(?:anything|something|things|stuff|everything|any files?(?: or folders?)?|(?:the |my )?files?(?: (?:or|and) folders?)?|any(?: of (?:the|my))? files|a file|"
          r"(?:any |my )?folders?|(?:any |my )?documents?|any data|data)")
_FILES = re.compile(r"^(%s(?:(?:\s*,\s*|\s+(?:or|and)\s+|\s*,\s*(?:or|and)\s+)%s)*)\s+(?:%s(?:\s+(?:that (?:is|are)\s+)?(outside(?: of)?|inside(?: of)?|in|within|"
                    r"from|under|below|on)\s+(.+))?|(.+))$" % (_VERB, _VERB, _THING), re.I)
_KNOWN_FOLDERS = {"desktop": "~/Desktop", "documents": "~/Documents", "downloads": "~/Downloads", "pictures": "~/Pictures", "music": "~/Music",
                  "videos": "~/Videos", "home": "~", "~": "~"}
_NOT_A_NAME = frozenset("a an any all every each this that these those or and but not except unless if when while other another same current wrong "
                        "important private old new everything anything something it them".split())

KNOWN_COMMANDS = frozenset(
    "sudo su git docker podman kubectl helm terraform ansible npm npx yarn pnpm pip pip3 pipx apt apt-get snap brew cargo gem go make rm rmdir mv cp dd "
    "chmod chown curl wget ssh scp sftp rsync ftp nc telnet python python3 node bash sh perl ruby php systemctl service reboot shutdown kill killall "
    "pkill crontab mount umount mkfs fdisk iptables nft psql mysql sqlite3 mongo redis-cli aws gcloud az gh ffmpeg tar zip unzip find xargs".split())
INSTALL = [["apt", "install"], ["apt-get", "install"], ["aptitude"], ["dpkg"], ["snap"], ["flatpak"], ["pip"], ["pip3"], ["pipx"], ["npm"], ["npx"], ["yarn"],
           ["pnpm"], ["cargo", "install"], ["gem", "install"], ["go", "install"], ["brew"]]
ROOT = [["sudo"], ["su"], ["doas"], ["pkexec"], ["runuser"]]

GROUPS: dict[str, str] = {                   # name: what the preview says it covers
    "browser": "every browser tool: opening pages, clicking, typing, reading pages",
    "desktop": "every desktop tool: the mouse, the keyboard, screenshots, starting apps",
    "shell": "every shell command, also in the background",
    "mcp": "every tool of a connected MCP server",
    "team": "every message and reply to another program",
    "memory": "every change of the program's memory file",
}
_GROUP_TEXTS = (
    ("browser", re.compile(r"^(?:(?:use|using|open|opening|touch|touching|control|controlling)\s+(?:the |a |any |your )?(?:web )?browser|"
                           r"brows(?:e|ing) the (?:web|internet))$", re.I)),
    ("desktop", re.compile(r"^(?:use|using|control|controlling|touch|touching|move|moving)\s+(?:the |your )?(?:desktop|mouse|keyboard|screen)"
                           r"(?:(?:,| or| and) (?:the )?(?:desktop|mouse|keyboard|screen))*$", re.I)),
    ("shell", re.compile(r"^(?:(?:use|using|open|opening|touch|touching)\s+(?:the |a |any )?(?:shell|terminal|command line)|"
                         r"run(?:ning)?\s+(?:any |shell |any shell |a )?commands?|run(?:ning)? anything in (?:the |a )?(?:shell|terminal))$", re.I)),
    ("mcp", re.compile(r"^(?:use|using|call|calling)\s+(?:any |the )?(?:mcp|connected|external) (?:tools?|servers?)$", re.I)),
    ("team", re.compile(r"^(?:(?:send|sending|write|writing)\s+(?:(?:a |any )?(?:messages?|notes?|anything) )?to|messag(?:e|ing)|talk(?:ing)? to|contact(?:ing)?)\s+"
                        r"(?:any |an)?(?:other )?programs?$", re.I)),
    ("memory", re.compile(r"^(?:chang(?:e|ing)|writ(?:e|ing) to|edit(?:ing)?|updat(?:e|ing))\s+(?:your|its|their|the) memory$", re.I)),
)
_INSTALL = re.compile(r"^install(?:ing)?\s+(?:any |new |any new )?(?:anything|software|packages?|programs?|apps?|tools?|things)$", re.I)
_ROOT = re.compile(r"^(?:(?:use|using|run|running)\s+(?:anything |commands? )?(?:with |as )?(?:root|admin(?:istrator)? rights)|becom(?:e|ing) root)$", re.I)
_PUSH = re.compile(r"^push(?:ing)?\s+(?:(?:any )?(?:code|commits?)(?:\s+to (?:git|github|gitlab))?|to (?:git|github|gitlab))$", re.I)
_RUN = re.compile(r"^(?:run|running|use|using|execute|executing|call|calling|start|starting)\s+(the commands? |commands? |the program )?(.+?)( commands?)?$", re.I)
_VISIT = re.compile(r"^(visit|go to|open|access|browse|use|navigate to|load)\s+(.+)$", re.I)
_VISITING = {"visiting": "visit", "going to": "go to", "opening": "open", "accessing": "access", "browsing": "browse", "using": "use",
             "navigating to": "navigate to", "loading": "load"}
_SITE_WORD = re.compile(r"^(?:the )?(?:web ?)?(?:sites?|pages?)\s+|\s+(?:web ?)?(?:sites?|pages?)$", re.I)
_ANY_BUT = re.compile(r"^(?:anything|other|any other|(?:any )?(?:other )?(?:web ?)?(?:sites?|pages?))\s+(?:except(?: for)?|other than|outside(?: of)?|but|than)\s+(.+)$", re.I)
_DOMAIN = re.compile(r"(?:https?://)?(?:\*\.)?((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62})/?", re.I)
_FILE_ENDINGS = frozenset("txt md pdf doc docx xls xlsx ppt pptx csv json xml yml yaml ini conf cfg log py js ts html htm css sh sql db zip tar gz png jpg "
                          "jpeg gif svg mp3 mp4 env key pem bak rs java rb go php".split())
_NUMBER = r"([0-9]{1,3}(?:[,' ][0-9]{3})+|[0-9]+(?:\.[0-9]{1,2})?)\s*(k|thousand|million)?"
_PER = r"(?:\s+(?:(?:in |for |during )?(?:per|a|each|every|one|any|any single)\s+(?:single )?(run|task|job|day)|(today|daily)))?"
_COST = re.compile(r"^(?:(?:doing |running |starting )?(?:anything|something|a run|any run|a task|any task)\s+(?:that\s+)?(?:will\s+|can\s+|could\s+)?)?"
                   r"(?:costs?|costing|spend|spending|pay|paying|use|using)\s+(?:more than|over|above|beyond)\s+(?:(\$)\s*)?" + _NUMBER +
                   r"\s*(\$|dollars?|usd|bucks|tokens)?" + _PER + "$", re.I)
_RUNS_COST = re.compile(r"^(?:let|letting)\s+(?:a|any)\s+(?:run|task|program)\s+(cost|spend|use)\s+", re.I)
_WORK = (r"(?:run|running|work|working|start(?:ing)?|act|acting|be active|do(?:ing)? (?:anything|things|work|something)|start(?:ing)? (?:anything|work|a run|runs))")
_TIME = r"([0-9]{1,2})(?::([0-5][0-9]))?\s*(am|pm|a\.m\.|p\.m\.|o'clock)?"
_HOURS = re.compile(r"^%s\s+(?:(?:between|from)\s+%s\s+(?:and|to|until|till|-)\s+%s|(after|before)\s+%s|(at night)|(on (?:the )?weekends?)|on ([a-z]+?)s?)$"
                    % (_WORK, _TIME, _TIME, _TIME), re.I)
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_ANYTHING = re.compile(r"^(?:do(?:ing)?|us(?:e|ing))\s+(?:anything|any tools?|something)$", re.I)
_TIMES_HINT = "Write times like 22:00 or 10 pm, so that morning and evening cannot be mixed up."


class NotExact(Exception):
    """Why a sentence stays guidance. The text is a hint for the user, or ""."""


def tidy(sentence: Any) -> str:
    text = " ".join(str(sentence or "").split())
    for a, b in (("\u2019", "'"), ("\u2018", "'"), ("\u201c", '"'), ("\u201d", '"')):
        text = text.replace(a, b)
    return text


def compile_rule(sentence: str) -> tuple[dict | None, str]:
    """(check, hint). ``check`` is None for a rule that stays guidance only."""
    text = tidy(sentence).rstrip(".! ")
    try:
        check = _compile(text)
    except NotExact as exc:
        return None, str(exc)
    return (check, "") if check is not None and not problem(check) else (None, "")


def _compile(text: str) -> dict | None:
    while not (_NEVER.match(text) or _ONLY.match(text)):
        shorter = _FILLER.sub("", text)
        if shorter == text:
            break
        text = shorter
    only = False
    if (found := _ASKS.match(text)) is not None:
        action = ASK
    elif (found := _NEVER.match(text)) is not None:
        action = BLOCK
    elif (found := _ONLY.match(text)) is not None:
        action, only = BLOCK, True
    else:
        raise NotExact("Begin with \"never\", \"only\" or \"ask me before\".")
    rest = text[found.end():]
    shorter = _UNLESS.sub("", rest)
    if shorter != rest:
        if only:
            return None
        action, rest = ASK, shorter
    if only:
        return _files(rest, action, True) or _sites(rest, action, True)
    for attempt in (_simple, _cost, _hours, _files, _sites, _commands):
        check = attempt(rest, action)
        if check is not None:
            return check
    return None


def _simple(rest: str, action: str) -> dict | None:
    for group, pattern in _GROUP_TEXTS:
        if pattern.match(rest):
            return {"kind": "tools", "action": action, "group": group}
    for pattern, names, label in ((_INSTALL, INSTALL, "install software"), (_ROOT, ROOT, "get administrator rights"), (_PUSH, [["git", "push"]], "")):
        if pattern.match(rest):
            return {"kind": "commands", "action": action, "names": names, "label": label}
    if _ANYTHING.match(rest) and action == ASK:
        return {"kind": "anything", "action": ASK}
    return None


def _number(digits: str, scale: str | None) -> float:
    return float(re.sub(r"[,' ]", "", digits)) * {"k": 1000, "thousand": 1000, "million": 1_000_000}.get((scale or "").lower(), 1)


def _cost(rest: str, action: str) -> dict | None:
    rest = _RUNS_COST.sub(lambda m: m[1] + " ", rest)
    found = _COST.match(rest)
    if found is None:
        return None
    sign, digits, scale, unit, per, today = found.groups()
    unit = (unit or "").lower()
    limit = _number(digits, scale)
    span = "day" if today or (per or "").lower() == "day" else "run"
    if unit == "tokens" and not sign:
        return {"kind": "tokens", "action": action, "limit": int(limit), "per": span}
    if (sign or unit) and not (sign and unit == "tokens"):
        return {"kind": "cost", "action": action, "limit": limit, "per": span}
    raise NotExact("Say whether you mean dollars or tokens.")


def _minutes(hour: str, minute: str | None, half: str | None) -> int:
    value = int(hour)
    half = (half or "").replace(".", "").lower()
    if half in ("am", "pm"):
        if not 1 <= value <= 12:
            raise NotExact(_TIMES_HINT)
        value = value % 12 + (12 if half == "pm" else 0)
    elif minute is None and value <= 12:
        raise NotExact(_TIMES_HINT)
    if value > 24 or (value == 24 and minute not in (None, "00")):
        raise NotExact(_TIMES_HINT)
    return (value * 60 + int(minute or 0)) % 1440


def _hours(rest: str, action: str) -> dict | None:
    found = _HOURS.match(rest)
    if found is None:
        return None
    h1, m1, a1, h2, m2, a2, side, h3, m3, a3, night, weekend, day = found.groups()
    check: dict = {"kind": "hours", "action": action, "from": 0, "to": 0, "days": list(range(7))}
    if h1 is not None:
        check["from"], check["to"] = _minutes(h1, m1, a1), _minutes(h2, m2, a2)
        return check if check["from"] != check["to"] else None
    if side:
        at = _minutes(h3, m3, a3)
        check["from" if side.lower() == "after" else "to"] = at
        return check if at else None
    if night:
        raise NotExact("Say which hours the night has, for example \"between 22:00 and 6:00\".")
    if weekend:
        return {**check, "days": [5, 6]}
    names = {name.lower(): n for n, name in enumerate(DAYS)}
    return {**check, "days": [names[day.lower()]]} if day.lower() in names else None


def _folder(text: str, direct: bool = False) -> str:
    """The folder or file a sentence names, as "~/..." or an absolute path. Raises when that is not certain."""
    hint = "Put the name of the folder in quotation marks, for example \"Projects\"."
    text = text.strip()
    quoted = re.fullmatch(r"(?:the |my )?(?:folder |file |directory )?[\"'`]([^\"'`]+)[\"'`](?: folder| file| directory)?", text, re.I)
    if quoted:
        name = quoted[1].strip()
    else:
        text = re.sub(r"^(?:the|my|your|its|their)\s+", "", text, flags=re.I)
        marked = re.fullmatch(r"(?:(?:folder|directory|file)\s+(.+)|(.+?)\s+(?:folder|directory|file))", text, re.I)
        name = (marked[1] or marked[2]) if marked else text
        words = re.split(r"[\s,]+", name)
        # Several words only in quotation marks: in "the folder Projects on weekends" the end is not part of the name.
        if any(not w or w.lower() in _NOT_A_NAME for w in words) or len(words) > 1:
            raise NotExact(hint)
        sure = marked or name.startswith(("/", "~/")) or "/" in name or re.search(r"\.[A-Za-z0-9]{1,5}$", name)
        known = name.lower() in _KNOWN_FOLDERS
        if not sure and (direct or not (known or name[:1].isupper())):
            raise NotExact(hint)
    if name.lower() in _KNOWN_FOLDERS:
        return _KNOWN_FOLDERS[name.lower()]
    name = name.rstrip("/") or "/"
    parts = name.split("/")
    if ".." in parts or "." in parts or "" in parts[1:-1] or not name.isprintable() or re.search(r"[*?\[\]$`\\]", name) or len(name) > 200:
        raise NotExact("Write the folder without patterns, for example \"Projects\" or \"/srv/data\".")
    if name.startswith("~") and not name.startswith("~/"):
        raise NotExact(hint)
    return name if name.startswith(("/", "~")) else "~/" + name


def _files(rest: str, action: str, only: bool = False) -> dict | None:
    found = _FILES.match(rest)
    if found is None:
        return None
    verbs, where, place_, direct = found.groups()
    access: list[str] = []
    for verb in _listed(verbs.lower()):
        access += [a for a in _VERBS[_BASE[verb]] if a not in access]
    check: dict = {"kind": "files", "action": action, "access": [a for a in ("read", "change", "delete") if a in access], "where": "anywhere", "folder": ""}
    if direct:
        domain = _DOMAIN.fullmatch(direct)
        if only or domain and domain[1].rpartition(".")[2].lower() not in _FILE_ENDINGS:
            return None
        return {**check, "where": "inside", "folder": _folder(direct, True)}
    if not where:
        return None if only else check
    outside = where.lower().startswith("outside")
    if only and outside:
        return None
    return {**check, "where": "outside" if outside or only else "inside", "folder": _folder(place_)}


def _listed(text: str) -> list[str]:
    return [part for part in re.split(r"\s*,\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+", text.strip()) if part]


def _sites(rest: str, action: str, only: bool = False) -> dict | None:
    for ing, base in _VISITING.items():
        if rest.lower().startswith(ing + " "):
            rest = base + rest[len(ing):]
    found = _VISIT.match(rest)
    if found is None:
        return None
    verb, what = found[1].lower(), found[2]
    others = _ANY_BUT.match(what)
    if others:
        if only:
            return None
        what = others[1]
    said = bool(_SITE_WORD.search(what))
    sites = []
    for part in _listed(_SITE_WORD.sub("", what)):
        domain = _DOMAIN.fullmatch(part.strip("\"'"))
        if domain is None or (not said and verb not in ("visit", "go to", "browse", "navigate to")
                              and domain[1].rpartition(".")[2].lower() in _FILE_ENDINGS):
            return None
        sites.append(domain[1].lower().removeprefix("www."))
    return {"kind": "sites", "action": action, "where": "outside" if others or only else "inside", "sites": sites} if sites else None


def _commands(rest: str, action: str) -> dict | None:
    found = _RUN.match(rest)
    if found is None:
        return None
    said = bool(found[1] or found[3])
    names = []
    for part in _listed(found[2]):
        quoted = re.fullmatch(r"[\"'`](.+)[\"'`]", part)
        words = (quoted[1] if quoted else part).split()
        if not words or len(words) > 4 or any(not re.fullmatch(r"[A-Za-z0-9][\w.+:-]*", w) for w in words):
            return None
        if not (quoted or said) and words[0].lower() not in KNOWN_COMMANDS:
            raise NotExact("If you mean a command, put it in quotation marks, for example \"git push\".")
        if not quoted and len(words) > 2:
            raise NotExact("Put the command in quotation marks, for example \"git push\".")
        names.append([w if quoted else w.lower() for w in words])
    return {"kind": "commands", "action": action, "names": names, "label": ""} if names else None


# -- the stored check -------------------------------------------------------------------------------
def problem(check: Any) -> str:
    """What is wrong with a stored check; "" when nothing is. The caller then refuses, it never skips the rule."""
    def number(value: Any, low: float, high: float, whole: bool = False) -> bool:
        return isinstance(value, int if whole else (int, float)) and not isinstance(value, bool) and low <= value <= high
    if not isinstance(check, dict) or check.get("action") not in (BLOCK, ASK):
        return "action"
    kind = check.get("kind")
    if kind == "files":
        access, where, folder = check.get("access"), check.get("where"), check.get("folder")
        if not isinstance(access, list) or not access or any(a not in ("read", "change", "delete") for a in access):
            return "access"
        if where not in ("anywhere", "inside", "outside") or not isinstance(folder, str):
            return "where"
        return "" if where == "anywhere" or folder == "~" or folder.startswith(("/", "~/")) and ".." not in folder.split("/") else "folder"
    if kind == "commands":
        names = check.get("names")
        return "" if isinstance(names, list) and 0 < len(names) <= MAX_ITEMS and all(
            isinstance(n, list) and n and all(isinstance(w, str) and w for w in n) for n in names) else "names"
    if kind == "tools":
        return "" if check.get("group") in GROUPS else "group"
    if kind == "sites":
        sites = check.get("sites")
        return "" if check.get("where") in ("inside", "outside") and isinstance(sites, list) and 0 < len(sites) <= MAX_ITEMS and all(
            isinstance(s, str) and _DOMAIN.fullmatch(s) for s in sites) else "sites"
    if kind in ("cost", "tokens"):
        return "" if number(check.get("limit"), 0.01, 1e9) and check.get("per") in ("run", "day") else "limit"
    if kind == "hours":
        days = check.get("days")
        return "" if number(check.get("from"), 0, 1439, True) and number(check.get("to"), 0, 1439, True) and isinstance(days, list) and days and all(
            number(d, 0, 6, True) for d in days) else "hours"
    return "" if kind == "anything" and check["action"] == ASK else "kind"


# -- words for it -----------------------------------------------------------------------------------
def _and(words: list[str]) -> str:
    return words[0] if len(words) == 1 else "%s and %s" % (", ".join(words[:-1]), words[-1])


def place(folder: str) -> str:
    if folder == "~":
        return "the program's home folder"
    return "\"%s\" in the program's home folder" % folder[2:] if folder.startswith("~/") else "\"%s\"" % folder


def clock(minutes: int) -> str:
    return "%02d:%02d" % divmod(minutes, 60)


_WHAT = {"read": "reading", "change": "changing or creating", "delete": "deleting or moving away"}
_UNSURE = ("Cybertron asks you about commands it cannot look into (scripts, variables, programs it does not know), about connected tools (MCP) "
           "and about the mouse and keyboard, because they could do it too.")
_SETTINGS = "Changing hidden settings files of the program needs your OK, because they can change what commands do."
_LET_THROUGH = ("Commands that Cybertron cannot look into, connected tools (MCP), and the mouse and keyboard are let through. This rule has gaps.")


def preview(check: dict, unsure: str = ASK) -> list[str]:
    """What is enforced, as sentences: first the rule, then how far it reaches."""
    ask = check["action"] == ASK
    does = "Asks you before" if ask else "Blocks"
    kind = check["kind"]
    if kind == "files":
        what = _and([_WHAT[a] for a in check["access"]])
        where = {"anywhere": "any file", "inside": "%s and everything in it" % place(check["folder"]),
                 "outside": "anything outside %s" % place(check["folder"])}[check["where"]]
        lines = ["%s %s %s." % (does, what, where), "Applies to the file tools and to shell commands. Links are followed to where they lead."]
        if "delete" in check["access"] and "change" not in check["access"]:
            lines.append("Overwriting a file that exists needs your OK too. Editing a part of a file is not deleting.")
        lines.append(_SETTINGS)
        if "delete" in check["access"] or "change" in check["access"]:
            lines.append("Copying a folder over one that exists needs your OK, and so does a command that names very many files.")
    elif kind == "commands":
        names = _and(["\"%s\"" % " ".join(n) for n in check["names"]])
        lines = ["%s commands that %s: %s." % (does, check["label"], names) if check.get("label") else "%s these commands: %s." % (does, names)
                 if len(check["names"]) > 1 else "%s the command %s." % (does, names), _SETTINGS]
    elif kind == "tools":
        lines = ["%s %s." % (does, GROUPS[check["group"]])]
        if check["group"] == "browser":
            lines.append("A shell command could still load a page. Add a rule about commands to cover that.")
        return lines
    elif kind == "sites":
        names = _and(check["sites"])
        lines = ["%s opening %s." % (does, "any website other than %s" % names if check["where"] == "outside" else names),
                 "Applies to the addresses a program opens, with every subdomain such as www. A link it clicks on a page, or a page that "
                 "forwards, is not covered.", _SETTINGS]
    elif kind in ("cost", "tokens"):
        amount = "$%.2f" % check["limit"] if kind == "cost" else "%s tokens" % format(int(check["limit"]), ",")
        span = "one run" if check["per"] == "run" else "all runs of a day together"
        lines = ["Asks you before %s can use more than %s, and again after each further %s." % (span, amount, amount) if ask else
                 "Stops programs before %s can use more than %s." % (span, amount),
                 "Counts what AI models cost, checked before every model call, with the calls that other programs are making. The last answer, and the "
                 "condensing of a long conversation, can go a little over it. Things bought on websites are not counted."]
        if kind == "cost":
            lines.append("For a model without a price Cybertron asks you, because it cannot count. Prices are entered under Flight recorder.")
        return lines
    elif kind == "hours":
        when = "" if len(check["days"]) == 7 else " on %s" % _and([DAYS[d] for d in check["days"]])
        if check["from"] or check["to"]:
            when += " between %s and %s" % (clock(check["from"]), clock(check["to"]) if check["to"] else "24:00")
        return ["%s%s." % ("Asks you before a program goes on working" if ask else "Programs do not work", when),
                "By the clock of the grid. Checked before every step, also for routines and triggers."]
    else:
        return ["Asks you before every single tool use. Questions to you and answers in the chat need no OK."]
    return [*lines, _UNSURE if unsure == ASK else _LET_THROUGH]
