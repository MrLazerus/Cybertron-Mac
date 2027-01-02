"""The third choice for approvals, "before anything leaves" (``outside``), and the approval card of a team's lead.

The promise to the user: nothing that such a program does reaches anything outside Cybertron without a card for
exactly that call. Everything here decides from a row of ``programs`` and the call alone; ``runtime.py`` asks.

* What can carry something out: every MCP tool (an HTTP server is contacted by the control server, whatever the
  program's own network is), a request with a stored secret (the control server sends it, too), and, when the program can reach out at all, everything that runs a command or acts in
  the browser or on the desktop. Without internet, local network and sudo the firewall lets nothing out.
* A file stays inside, unless the computer runs it or reads it by itself: a start file of the shell would turn the
  next harmless command that the user approves into another one.
* "Always allow" exists only for opening web pages.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import PurePosixPath
from typing import Any

from cybertron_common.toolspecs import TOOL_CLASS

from . import serialize

log = logging.getLogger("cybertron.outside")

MCP_PREFIX = "mcp__"
REQUEST_TOOL = "secret_http_request"        # secret_requests.NAME; its grants begin with it
CARD_TOOL = "approval_card"
# Opening pages: the only calls for which the user can choose "always allow".
PAGE_TOOLS = frozenset({"browser_navigate", "browser_back", "browser_tabs"})
_LOOKING = frozenset({"browser_snapshot", "browser_wait", "browser_scroll", "desktop_screenshot"})
_RUNNING = frozenset({"shell_exec", "shell_background"})
_WRITING = frozenset({"file_write", "file_edit"})
# http and https, or an address without a scheme; with a port only where no scheme can be meant. Everything else can
# be a page that the program wrote itself (file:, data:, a path), and a page can send.
_WEB_ADDRESS = re.compile(r"https?://|(localhost|[\w-]+(\.[\w-]+)+):\d+([/?#]|$)|[^\s/:?#~]+([/?#]|$)", re.IGNORECASE)

# name -> (longest, required, what the model is told)
CARD_FIELDS = {
    "action": (200, True, "What happens if the user approves, in one line, e.g. 'Publish the blog post'."),
    "content": (20_000, True, "Exactly what would leave, in full: the text, the order, the changes. Not a summary."),
    "destination": (500, True, "Where it goes: the address, the site and page, the people who get it."),
    "account": (200, False, "The account or identity it is done with."),
    "cost": (200, False, "What it costs, with the currency. Leave it out when it costs nothing."),
    "when": (200, False, "When it happens, if not right away."),
    "version": (100, False, "Which version of the content this is."),
    "open_findings": (4_000, False, "What the check found that is still open. Never leave out a known problem."),
}
_MANY_LINES = ("content", "open_findings")
CARD_SPEC = {
    "type": "function",
    "function": {
        "name": CARD_TOOL,
        "description": (
            "Ask the user to approve one action that leaves Cybertron: sending, publishing, ordering, changing something "
            "outside. They see a card with exactly what you write here and approve or deny it. Use it once the work is "
            "finished and checked. An approval counts for exactly this, once."),
        "parameters": {
            "type": "object",
            "properties": {name: {"type": "string", "description": "%s At most %d characters." % (text, limit)}
                           for name, (limit, _, text) in CARD_FIELDS.items()},
            "required": [name for name, (_, required, _) in CARD_FIELDS.items() if required],
            "additionalProperties": False,
        },
    },
}
CARD_APPROVED = (
    "The user approved exactly this, once: %s\nDo it now with your own tools if you can. Each step that leaves Cybertron still "
    "shows the user its own card. If you cannot do it yourself, tell the user that it is approved and waits for them. If it "
    "fails, do not try again: say what happened. Any change to the content, the destination or the cost needs a new card.")


def chosen(program: dict) -> bool:
    return serialize.approval_mode(program) == serialize.OUTSIDE


def reaches_out(program: dict) -> bool:
    """Can anything that runs on this program's computer get out, as far as its row says? When in doubt: yes."""
    return (program.get("allow_internet", 1) != 0 or bool(program.get("allow_sudo"))
            or program.get("local_network") not in (None, "", "[]"))


def depends_on_network(name: str) -> bool:
    """Does this call need a card only when the program can reach out?"""
    return name in _RUNNING or name in _WRITING or (TOOL_CLASS.get(name) == "screen" and name not in _LOOKING)


def _runs_by_itself(program: dict, path: Any) -> bool:
    """Is this a place from which the computer runs or reads things without being told to? Hidden files and
    folders (.bashrc, .config/autostart, .git/hooks), ~/bin, and everything outside the home folder and /tmp."""
    text = str(path or "")
    parts = PurePosixPath("/" + text.lstrip("/") if text.startswith("/") else text).parts
    home = ("/", "home", "program-%s" % (program.get("slug") or ""))
    if parts[:1] == ("~",):
        parts = parts[1:]
    elif parts[:3] == home:
        parts = parts[3:]
    elif parts[:2] == ("/", "tmp"):
        parts = parts[2:]
    elif parts[:1] == ("/",):
        return True
    if parts[:2] == (".cybertron", "inbox"):
        parts = parts[2:]
    return parts[:1] == ("bin",) or any(part.startswith(".") for part in parts)         # ".." too


def needs_card(program: dict, name: str, args: dict) -> bool:
    """For a program with the choice "outside". ``program`` can have two marks that are no columns:
    ``unsure_reach`` (nobody can say for certain that it is cut off) and ``command_servers`` (MCP servers that
    start by themselves on its computer, from files that it may be able to change)."""
    if name.startswith((MCP_PREFIX, REQUEST_TOOL)):
        return True
    if not depends_on_network(name) or not (reaches_out(program) or program.get("unsure_reach")):
        return False
    if name in _WRITING:
        return bool(program.get("command_servers")) or _runs_by_itself(program, args.get("path"))
    if name in ("desktop_windows", "browser_tabs") and (args.get("action") or "list") == "list":
        return False
    return not (can_always(program, name, args) and name in serialize.loads(program.get("allowed_tools"), []))


def sent_args(program: dict, name: str, args: dict, approved: bool) -> dict:
    """What goes to the program's computer. A path is only text here: the folder the shell is in, or a link, can make
    "notes.txt" a start file. So a write without a card says so, and the computer refuses it when the file
    really is in such a place (programd, files.py). The program is told to ask with the full path."""
    args = {key: value for key, value in args.items() if key != "plain_only"}       # never the model's word
    if name in _WRITING and not approved and chosen(program) and (reaches_out(program) or program.get("unsure_reach")):
        args["plain_only"] = True
    return args


def can_always(program: dict, name: str, args: dict) -> bool:
    """May the user choose "always allow" for this call?"""
    if name == CARD_TOOL:
        return False
    if not chosen(program):
        return True
    if name not in PAGE_TOOLS:
        return False
    url = args.get("url")
    return not url or (isinstance(url, str) and bool(_WEB_ADDRESS.match(url.strip())))


def kept_tools(tools: list) -> list[str]:
    """What stays of an "always allowed" list. Also for an older version, which reads "ask" and this list."""
    return [tool for tool in tools if tool in PAGE_TOOLS]


def template_row(db, program_id: int) -> dict | None:
    """Which team template the program was made from; None for every other one. The id alone is not enough:
    an older version can have given the id of a deleted program to another one."""
    return db.one("SELECT t.* FROM team_template_programs t JOIN programs p ON p.id=t.program_id AND p.slug IS t.slug "
                  "AND p.created_at IS t.created_at WHERE t.program_id=?", (program_id,))


def is_lead(db, program_id: int) -> bool:
    row = template_row(db, program_id)
    return row is not None and bool(row["lead"])


def _seen(text: str, lines: bool) -> str:
    """Without characters that nobody sees: some of them turn the order of the text around them."""
    text = "".join(c for c in text if c in "\u200c\u200d" or (lines and c in "\n\t") or unicodedata.category(c) not in ("Cc", "Cf", "Cs"))
    return text.strip() if lines else " ".join(text.split())


def check_card(args: dict) -> tuple[dict, str]:
    """(what the card shows, why there is no card). The card shows everything that the model has written."""
    unknown = sorted(set(map(str, args)) - set(CARD_FIELDS))
    if unknown:
        return {}, "approval_card has no %s. It has: %s." % (", ".join(unknown)[:200], ", ".join(CARD_FIELDS))
    card = {}
    for name, (limit, required, _) in CARD_FIELDS.items():
        value = args.get(name)
        if value is not None and not isinstance(value, str):
            return {}, "approval_card: '%s' must be text." % name
        if value and name not in _MANY_LINES:
            value = value.replace("\r", " ").replace("\n", " ").replace("\t", " ")
        elif value:
            value = value.replace("\r\n", "\n").replace("\r", "\n")
        value = _seen(value or "", name in _MANY_LINES)
        if required and not value:
            return {}, "approval_card needs '%s'. The user decides on what the card says." % name
        if len(value) > limit:
            return {}, ("approval_card: '%s' has %d characters, the limit is %d. Put a long text in a file, and name the file and "
                        "what matters in it here." % (name, len(value), limit))
        if value:
            card[name] = value
    return card, ""
