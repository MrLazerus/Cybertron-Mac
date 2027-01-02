"""What the Code tab keeps: sessions, their messages, what the model gets to read, changed files and rules.

None of these tables refers to another one in the SQL sense, and no existing table has changed. So an older version
works on this database as if they were not there. It can delete a program without clearing them, and its id can
then go to a new program: ``reconcile`` removes such rows at the next start."""

from __future__ import annotations

import difflib
import json
import re
from typing import Any

from . import serialize

SCHEMA = """
CREATE TABLE IF NOT EXISTS code_sessions(id INTEGER PRIMARY KEY AUTOINCREMENT, program_id INTEGER, slug TEXT,
     program_created TEXT, title TEXT, folder TEXT, mode TEXT, provider_id INTEGER, model TEXT, accepted TEXT, status TEXT,
     detail TEXT, todos TEXT, prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0, created_at TEXT,
     updated_at TEXT);
CREATE TABLE IF NOT EXISTS code_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, role TEXT, kind TEXT,
     content TEXT, reasoning TEXT, tool TEXT, created_at TEXT, unread INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS code_history(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, msg TEXT);
CREATE TABLE IF NOT EXISTS code_changes(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, path TEXT, existed INTEGER,
     is_there INTEGER, old_text TEXT, new_text TEXT, updated_at TEXT, UNIQUE(session_id, path));
CREATE TABLE IF NOT EXISTS code_rules(program_id INTEGER PRIMARY KEY, slug TEXT, program_created TEXT, rules TEXT);
CREATE TABLE IF NOT EXISTS code_settings(program_id INTEGER PRIMARY KEY, slug TEXT, program_created TEXT, heavy INTEGER DEFAULT 0, later TEXT, watch TEXT);
CREATE INDEX IF NOT EXISTS idx_code_sessions_program ON code_sessions(program_id, id);
CREATE INDEX IF NOT EXISTS idx_code_messages_session ON code_messages(session_id, id);
CREATE INDEX IF NOT EXISTS idx_code_history_session ON code_history(session_id, id);
"""

_PARTS = ("code_messages", "code_history", "code_changes")
MAX_CHANGED_FILES = 500         # of one session
CONTEXT_LINES = 3
MATCH_LINES = 3000              # more changed lines than this are shown as taken out and put in, without matching them
MAX_DIFF_LINES = 4000           # sent to the browser for one file
MAX_DIFF_LINE = 2000


def reconcile(db: Any) -> None:
    """Remove what belongs to no program any more, or to another one that had the same id."""
    same = "SELECT 1 FROM programs p WHERE p.id=%s.program_id AND p.slug=%s.slug AND p.created_at IS %s.program_created"
    for table in ("code_sessions", "code_rules", "code_settings"):
        if not db.q("SELECT 1 AS n FROM %s LIMIT 1" % table):
            continue                # nothing of ours yet: a database from long ago may lack columns of programs
        db.x("DELETE FROM %s WHERE NOT EXISTS (%s)" % (table, same % (table, table, table)))
    for table in _PARTS:
        db.x("DELETE FROM %s WHERE session_id NOT IN (SELECT id FROM code_sessions)" % table)


def remove_program(db: Any, program_id: int) -> None:
    for table in _PARTS:
        db.x("DELETE FROM %s WHERE session_id IN (SELECT id FROM code_sessions WHERE program_id=?)" % table, (program_id,))
    db.x("DELETE FROM code_sessions WHERE program_id=?", (program_id,))
    db.x("DELETE FROM code_rules WHERE program_id=?", (program_id,))
    db.x("DELETE FROM code_settings WHERE program_id=?", (program_id,))


def remove_session(db: Any, session_id: int) -> None:
    with db.tx():
        for table in _PARTS:
            db.x("DELETE FROM %s WHERE session_id=?" % table, (session_id,))
        db.x("DELETE FROM code_sessions WHERE id=?", (session_id,))


# -- rules ----------------------------------------------------------------------------------------
def get_rules(db: Any, program_id: int) -> list[dict]:
    row = db.one("SELECT rules FROM code_rules WHERE program_id=?", (program_id,))
    return [r for r in serialize.loads(row["rules"], []) if isinstance(r, dict)] if row else []


def set_rules(db: Any, program: dict, rules: list[dict]) -> None:
    db.x("INSERT OR REPLACE INTO code_rules(program_id, slug, program_created, rules) VALUES(?,?,?,?)",
         (program["id"], program["slug"], program["created_at"], serialize.dumps(rules)))


# -- settings of a program ------------------------------------------------------------------------------
def heavy(db: Any, program_id: int) -> bool:
    """Has the user turned "Heavy coding" on for this program? Off until they do."""
    row = db.one("SELECT heavy FROM code_settings WHERE program_id=?", (program_id,))
    return bool(row and row["heavy"])


def decided(db: Any, program_id: int) -> bool:
    """Was the switch ever set for this program, by the user or by code_teams.py? Every other setting needs it to be on first."""
    return db.one("SELECT 1 AS n FROM code_settings WHERE program_id=?", (program_id,)) is not None


def later(db: Any, program_id: int) -> list[str]:
    """Files that run later and have changed since the user last let a command use the network."""
    row = db.one("SELECT later FROM code_settings WHERE program_id=?", (program_id,))
    return [p for p in serialize.loads(row["later"], []) if isinstance(p, str)] if row else []


LOST = "lost"


def watch(db: Any, program_id: int) -> str:
    """Which start of the program's tools the list above is from. With "!" behind it a command has been sent whose answer has
    not come. ``LOST``: that answer can never come, so what the command has changed is not known."""
    row = db.one("SELECT watch FROM code_settings WHERE program_id=?", (program_id,))
    return str(row["watch"] or "") if row else ""


def watch_sent(state: str) -> str:
    return LOST if state in (LOST, "!") else state if state.endswith("!") else state + "!"


def watch_answered(state: str, instance: Any) -> str:
    """After an answer. ``instance``: the start it comes from."""
    if state == LOST or not isinstance(instance, str) or not re.fullmatch(r"\w{1,64}", instance):
        return state
    return instance if not state.endswith("!") or state in ("!", instance + "!") else LOST


def set_setting(db: Any, program: dict, **values: Any) -> None:
    """``heavy`` (0 or 1), ``later`` (a list) or ``watch`` (a text)."""
    with db.tx():
        db.x("INSERT OR IGNORE INTO code_settings(program_id, slug, program_created) VALUES(?,?,?)",
             (program["id"], program["slug"], program["created_at"]))
        for key, value in values.items():
            db.x("UPDATE code_settings SET %s=? WHERE program_id=?" % {"heavy": "heavy", "later": "later", "watch": "watch"}[key],
                 (serialize.dumps(value) if key == "later" else value, program["id"]))


# -- characters that cannot be seen -----------------------------------------------------------------------
# Not shown by a browser, or change the order of the others: what somebody reads would not be what is there.
_UNSEEN = ("\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u00ad\u034f\u061c\u115f\u1160\u180e\u200b-\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0e"
           "\ufeff\uffa0\U000e0000-\U000e01ef")
# This one makes a sign before it a coloured one, which is fine; behind anything else it is only hidden.
_COLOUR = "(?<![#*0-9\u00a9\u00ae\u203c-\u3299\U0001f000-\U0001faff])\ufe0f"
UNSEEN = re.compile("[%s]|%s" % (_UNSEEN, _COLOUR))
UNSEEN_OR_RETURN = re.compile("[\r%s]|%s" % (_UNSEEN, _COLOUR))


def visible(text: str) -> str:
    """With a sign in the place of each of them."""
    return UNSEEN.sub(lambda m: "\u27e8U+%04X\u27e9" % ord(m[0]), text)


def unseen(*texts: Any) -> str:
    """Which of them are in the texts, for a warning: "U+200B (2 times), U+202E"."""
    found: dict[str, int] = {}
    for text in texts:
        for char in UNSEEN.findall(text) if isinstance(text, str) else ():
            found[char] = found.get(char, 0) + 1
    names = ["U+%04X%s" % (ord(c), " (%d times)" % n if n > 1 else "") for c, n in sorted(found.items())]
    return ", ".join(names[:8]) + (" and others" if len(names) > 8 else "")


# -- API objects ------------------------------------------------------------------------------------
def session(row: dict) -> dict:
    return {"id": row["id"], "program_id": row["program_id"], "title": row["title"] or "", "folder": row["folder"] or "",
            "mode": row["mode"] or "build", "provider_id": row["provider_id"], "model": row["model"] or "",
            "status": row["status"] or "idle", "status_detail": row["detail"] or "",
            "todos": serialize.loads(row["todos"], []), "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0), "created_at": row["created_at"],
            "updated_at": row["updated_at"]}


def message(row: dict, streaming: bool = False) -> dict:
    return {"id": row["id"], "session_id": row["session_id"], "role": row["role"], "kind": row["kind"],
            "content": row["content"] or "", "reasoning": row["reasoning"] or "", "tool": serialize.loads(row["tool"], None),
            "streaming": streaming, "created_at": row["created_at"]}


# -- changed files ---------------------------------------------------------------------------------
def note_changes(db: Any, session_id: int, changes: list[dict]) -> int:
    """Keep for every file what it was before the session first touched it, and what it is now. Returns how many
    files could not be kept because there are too many."""
    left_out = 0
    with db.tx():
        for change in changes:
            old = db.one("SELECT * FROM code_changes WHERE session_id=? AND path=?", (session_id, change["path"]))
            if old is not None:
                back = (bool(old["existed"]) == change["exists"]
                        and (not change["exists"] or (old["old_text"] is not None and old["old_text"] == change["after"])))
                if back:                # as it was before the session
                    db.x("DELETE FROM code_changes WHERE id=?", (old["id"],))
                else:
                    db.x("UPDATE code_changes SET is_there=?, new_text=?, updated_at=? WHERE id=?",
                         (int(change["exists"]), change["after"], serialize.now_iso(), old["id"]))
                continue
            count = db.one("SELECT COUNT(*) AS n FROM code_changes WHERE session_id=?", (session_id,))["n"]
            if count >= MAX_CHANGED_FILES:
                left_out += 1
                continue
            db.x("INSERT INTO code_changes(session_id, path, existed, is_there, old_text, new_text, updated_at) "
                 "VALUES(?,?,?,?,?,?,?)", (session_id, change["path"], int(change["existed"]), int(change["exists"]),
                                           change["before"], change["after"], serialize.now_iso()))
    return left_out


def _status(existed: bool, exists: bool) -> str:
    return "changed" if existed and exists else "added" if exists else "deleted"


def change_list(db: Any, session_id: int) -> list[dict]:
    return [{"path": r["path"], "status": _status(bool(r["existed"]), bool(r["is_there"])), "updated_at": r["updated_at"]}
            for r in db.q("SELECT path, existed, is_there, updated_at FROM code_changes WHERE session_id=? ORDER BY path", (session_id,))]


def change_diff(row: dict) -> dict:
    """A code_changes row for the viewer. ``known``: False when there is no text to compare (binary, or too big)."""
    existed, exists = bool(row["existed"]), bool(row["is_there"])
    known = (row["old_text"] is not None or not existed) and (row["new_text"] is not None or not exists)
    return {"path": row["path"], "status": _status(existed, exists), "known": known,
            **(diff(visible(row["old_text"] or ""), visible(row["new_text"] or "")) if known else {"hunks": [], "added": 0, "removed": 0, "cut": False})}


def diff(old: str, new: str, max_lines: int = MAX_DIFF_LINES) -> dict:
    """``{"hunks": [{"old", "new", "lines": [[" " | "-" | "+", text]]}], "added", "removed", "cut"}``; ``old`` and
    ``new`` are the line numbers a hunk starts at. Bounded work, whatever the texts are like."""
    a, b = old.split("\n"), new.split("\n")
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    mid_a, mid_b = a[head:len(a) - tail], b[head:len(b) - tail]
    if len(mid_a) + len(mid_b) > MATCH_LINES:
        codes = [("replace", 0, len(mid_a), 0, len(mid_b))]
    else:
        codes = difflib.SequenceMatcher(None, mid_a, mid_b).get_opcodes()
    edits = [(i1 + head, i2 + head, j1 + head, j2 + head) for tag, i1, i2, j1, j2 in codes if tag != "equal"]
    hunks: list[dict] = []
    end = added = removed = total = 0
    cut = False
    for i1, i2, j1, j2 in edits:
        added, removed = added + j2 - j1, removed + i2 - i1
        if cut:
            continue
        start = max(i1 - CONTEXT_LINES, end)
        if not hunks or start > end:
            if hunks:
                hunks[-1]["lines"] += [[" ", t] for t in a[end:min(end + CONTEXT_LINES, start)]]
                start = max(start, min(end + CONTEXT_LINES, start))
            hunks.append({"old": start + 1, "new": j1 - (i1 - start) + 1, "lines": []})
        hunks[-1]["lines"] += [[" ", t] for t in a[start:i1]] + [["-", t] for t in a[i1:i2]] + [["+", t] for t in b[j1:j2]]
        end = i2
        total = sum(len(h["lines"]) for h in hunks)
        if total > max_lines:
            hunks[-1]["lines"] = hunks[-1]["lines"][:len(hunks[-1]["lines"]) - (total - max_lines)]
            cut = True
    if hunks and not cut:
        hunks[-1]["lines"] += [[" ", t] for t in a[end:end + CONTEXT_LINES]]
    for hunk in hunks:
        hunk["lines"] = [[sign, t if len(t) <= MAX_DIFF_LINE else t[:MAX_DIFF_LINE] + " [...]"] for sign, t in hunk["lines"]]
    return {"hunks": hunks, "added": added, "removed": removed, "cut": cut}


# -- what the model reads -----------------------------------------------------------------------------
def history(db: Any, session_id: int) -> list[dict]:
    return [m for r in db.q("SELECT msg FROM code_history WHERE session_id=? ORDER BY id", (session_id,))
            if isinstance(m := serialize.loads(r["msg"], None), dict)]


def add_history(db: Any, session_id: int, msg: dict) -> None:
    db.x("INSERT INTO code_history(session_id, msg) VALUES(?,?)", (session_id, json.dumps(msg, ensure_ascii=False)))


def has_unread(db: Any, session_id: int) -> bool:
    """Has the user written something that the model has not been given yet?"""
    return db.one("SELECT 1 AS n FROM code_messages WHERE session_id=? AND unread=1 LIMIT 1", (session_id,)) is not None


def take_unread(db: Any, session_id: int) -> None:
    with db.tx():
        for row in db.q("SELECT id, content FROM code_messages WHERE session_id=? AND unread=1 ORDER BY id", (session_id,)):
            add_history(db, session_id, {"role": "user", "content": row["content"]})
            db.x("UPDATE code_messages SET unread=0 WHERE id=?", (row["id"],))


def replace_history(db: Any, session_id: int, messages: list[dict]) -> None:
    with db.tx():
        db.x("DELETE FROM code_history WHERE session_id=?", (session_id,))
        for msg in messages:
            add_history(db, session_id, msg)
