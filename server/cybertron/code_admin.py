"""The admin rules (admin/rules.py) for the coding agent of the Code tab.

The rules know the tools of the chat. Here a call of the coding agent is put into those words and given to the same
checks as a call in the chat, so that a rule means the same in both places. What comes back can only make the outcome
of code_rules.py stricter: code_agent.py never takes a card or a refusal away because of it.

A run of the Code tab has no row in ``runs``. It is known to the admin features by a text, ``code-<session>-<random>``,
which can never be the number of a run in the chat."""

from __future__ import annotations

import uuid
from typing import Any

from .admin import Verdict
from .code_rules import COMMAND

# What is the same thing in the chat. ``file_search`` is no tool there: it reads everything below a folder, as "grep -r" does.
_FILES = {"read_file": "file_read", "list_files": "file_list", "find_files": "file_search", "search": "file_search",
          "edit_file": "file_edit", "write_file": "file_write"}


def new_run(program_id: int, session_id: int) -> dict:
    return {"run_id": "code-%d-%s" % (session_id, uuid.uuid4().hex[:12]), "program_id": program_id, "session_id": session_id,
            "source": "user", "task": None}


def _whole(path: str) -> bool:
    """Does programd take it as it is? Only "~" and "~/" are the home folder there: "~x" is a file with that name."""
    return path == "~" or path.startswith(("/", "~/"))


def _from_home(path: str) -> str:
    return path if _whole(path) else "~" if path in ("", ".") else "~/" + path


def as_chat(name: str, args: dict, folder: str = "", path: str = "") -> tuple[str, dict]:
    """The tool and the arguments of the chat that mean this call. ``folder``: of the session, from the home folder on.
    ``path``: where a file really is. The other arguments stay, because a key of a provider can be in any of them."""
    if name == COMMAND:
        return "shell_exec", {**args, "cwd": _from_home(folder)}
    if name not in _FILES:
        return name, args
    asked = str(args.get("path") or "")
    if not _whole(asked):
        asked = _from_home((folder + "/" + asked) if folder not in ("", ".") else asked)
    # Both: the name that was asked for can be a link in a folder with a rule, and where it leads can have another one.
    return _FILES[name], {**args, "path": asked, "real_path": _from_home(path)}


async def check_tool(ctx: Any, run: dict, program: dict, name: str, args: dict, folder: str = "", path: str = "", again: bool = False) -> Verdict:
    """``again``: right before it is done, after the user was asked. The extra check by a model is not repeated then."""
    said = ctx.db.one("SELECT content FROM code_messages WHERE session_id=? AND role='user' ORDER BY id DESC LIMIT 1", (run["session_id"],))
    return await ctx.admin.before_tool(program, {**run, "request": str((said or {}).get("content") or ""), "again": again}, *as_chat(name, args, folder, path))
