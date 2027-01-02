"""Keeps the values of stored secrets out of what the server stores, shows and logs (SPEC section 15).

``Guard`` knows every secret that can be read at the moment and hands out a ``Redactor`` (cybertron_common/redact.py):
for one program, which names its own secrets, and for everything else, which names none. Of secrets that a program does
not have, only long ones are looked for in its texts, and their names are not said: a short one could be a word, and
the place where it disappears would tell the program something about it. Of those that it may use but not see
(``delivery`` "server") also only long ones: it could print a list of passwords and look which one disappears.

``Scrubber`` goes once over what was stored before: after the upgrade to this version, and whenever a secret is added.
In small steps, and it goes on where it was after a restart.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from typing import Any, Callable

from cybertron_common.redact import Redactor, header_values, label, secret_values

from . import audience, serialize, vault

log = logging.getLogger("cybertron.secrets")

FOREIGN_MIN = 16
SCRUB_ROWS = 40                     # per step
SCRUB_PAUSE_S = 0.02
SCRUBBED = "secrets_scrubbed"       # settings: {"of": which secrets, "table", "id"}
NOTHING = Redactor({})


class Guard:
    """``ctx.guard``. ``latest``: the one for texts of nobody in particular, as of the last look into the database."""

    def __init__(self, db: Any):
        self.db = db
        self.latest = NOTHING
        self._stamp: str | None = None
        self._made: dict[int | None, Redactor] = {}
        self._named: dict[int | None, dict[str, str | None]] = {}
        # (resource, its program; 0 = shared, {value: name}, does a program that has the resource get the values?)
        self._rows: list[tuple[int | None, int | None, dict[str, str], bool]] = []

    # -- which secrets there are ----------------------------------------------------------------------
    def stamp(self) -> str:
        """Another one when a secret, or who may use it, has changed. Made from what is in the database, which is
        encrypted, so it says nothing about the values."""
        db = self.db
        rows = [[tuple(row.values()) for row in db.raw(sql)] for sql in (
            "SELECT id, api_key, headers FROM providers ORDER BY id", "SELECT id, program_id, env, mcp, delivery FROM resources ORDER BY id",
            "SELECT kind, ref, program_ids FROM shared_audience ORDER BY kind, ref")]
        return hashlib.sha256(repr((db.vault.state == "ready", rows)).encode("utf-8", "replace")).hexdigest()

    def _load(self) -> None:
        stamp = self.stamp()
        if stamp == self._stamp:
            return
        rows: list[tuple[int | None, int | None, dict[str, str], bool]] = []
        for row in self.db.q("SELECT id, api_key, headers FROM providers"):
            found: dict[str, str] = {}
            secret_values({"API_KEY": self._good(row["api_key"])}, found)
            header_values(self._readable(serialize.loads(row["headers"], {})), found)
            rows.append((None, None, found, False))
        for row in self.db.q("SELECT id, program_id, env, mcp, delivery FROM resources"):
            found, cfg = {}, serialize.loads(row["mcp"], {})
            secret_values(self._readable(serialize.loads(row["env"], {})), found)
            secret_values(self._readable(cfg.get("env")), found)
            rows.append((row["id"], row["program_id"] or 0, found, row["delivery"] != "server"))
            rows.append((row["id"], row["program_id"] or 0, header_values(self._readable(cfg.get("headers"))), False))
        self._rows, self._made, self._named, self._stamp = rows, {}, {}, stamp
        self.latest = self._made[None] = self._make(None)

    @staticmethod
    def _good(value: Any) -> str:
        return "" if value is None or vault.unreadable(value) else str(value)

    @classmethod
    def _readable(cls, values: Any) -> dict[str, str]:
        return {str(name): cls._good(value) for name, value in values.items()} if isinstance(values, dict) else {}

    # -- redactors -------------------------------------------------------------------------------------
    def of(self, program_id: int | None) -> Redactor:
        """For texts of this program; None: for texts of nobody in particular (logs, the audit log, errors)."""
        try:
            self._load()
            made = self._made.get(program_id)
            if made is None:
                made = self._made[program_id] = self._make(program_id)
            return made
        except Exception as exc:        # a text must be stored all the same; the last known secrets are better than none
            log.error("the stored secrets could not be looked up for redaction: %s", type(exc).__name__)
            return self._made.get(program_id) or self.latest

    def _make(self, program_id: int | None) -> Redactor:
        rules = audience.restricted(self.db, audience.RESOURCE)
        named: dict[str, str] = {}
        others: dict[str, str] = {}
        cut: set[str] = set()
        for resource, owner, found, raw in self._rows:
            own = program_id is not None and resource is not None and (
                owner == program_id or (owner == 0 and audience.visible(rules, resource, program_id)))
            for value, name in found.items():
                if own and (raw or len(value) >= FOREIGN_MIN):
                    named.setdefault(value, name)
                    if raw:
                        cut.add(value)
                elif program_id is None or len(value) >= FOREIGN_MIN:
                    others.setdefault(value, "")
        back: dict[str, str | None] = {}
        for value, name in named.items():
            back[label(name)] = value if value in cut and label(name) not in back else None
        self._named[program_id] = back
        return Redactor({**others, **named}, cut=cut)

    def named(self, program_id: int) -> dict[str, str | None]:
        """What ``[secret NAME hidden]`` stands for in the texts of this program, for ``fill_in``. None: it must not be
        put back, because the name stands for more than one value, or the program does not get the value."""
        self.of(program_id)
        return self._named.get(program_id) or {}

    def text(self, text: str, program_id: int | None = None) -> str:
        return self.of(program_id).text(text) if isinstance(text, str) and text else text

    def value(self, value: Any, program_id: int | None = None) -> Any:
        return self.of(program_id).value(value)


# -- a message of the transcript -----------------------------------------------------------------------------
def clean_message(msg: dict, red: Redactor) -> dict:
    """A message of ``history``: only its texts. Roles, ids and the names of tools have to stay what they are. What
    other programs have sent (``_team``) stays as it was sent, and was looked at before it was sent."""
    if not red or isinstance(msg.get("_team"), dict):
        return msg
    new = dict(msg)
    for key in ("content", "reasoning_content"):
        if isinstance(new.get(key), str):
            new[key] = red.text(new[key])
    if isinstance(new.get("content"), list):
        new["content"] = [{**part, "text": red.text(part["text"])} if isinstance(part, dict) and isinstance(part.get("text"), str)
                          else part for part in new["content"]]
    if isinstance(new.get("tool_calls"), list):
        new["tool_calls"] = [_clean_call(call, red) for call in new["tool_calls"]]
    return new


def _clean_call(call: Any, red: Redactor) -> Any:
    function = call.get("function") if isinstance(call, dict) else None
    text = function.get("arguments") if isinstance(function, dict) else None
    if not isinstance(text, str) or not red.found_in(text):
        return call
    try:                                    # what goes back to the model has to stay valid JSON
        fresh = json.dumps(red.value(json.loads(text)), ensure_ascii=False)
        if red.found_in(fresh):             # in the name of a field, or put together by what JSON writes for a new line
            fresh = red.text(fresh)
            json.loads(fresh)
    except (ValueError, RecursionError):
        fresh = "{}"
    return {**call, "function": {**function, "arguments": fresh}}


# -- logs ------------------------------------------------------------------------------------------------------
class LogFormatter(logging.Formatter):
    """Around the formatter of a handler, so that also the text of an exception goes through it."""

    def __init__(self, inner: logging.Formatter, hide: Callable[[str], str]):
        super().__init__()
        self.inner, self.hide = inner, hide

    def format(self, record: logging.LogRecord) -> str:
        return self.hide(self.inner.format(record))


def guard_logs(guard: Guard) -> Callable[[], None]:
    """Every handler there is now. Returns what undoes it."""
    changed = []
    for handler in logging.getLogger().handlers:
        inner = handler.formatter
        while isinstance(inner, LogFormatter):
            inner = inner.inner             # of a server that has ended (tests)
        changed.append((handler, inner))
        # Not ``guard.text``: a handler is locked while it formats, and must not wait for the database then.
        handler.setFormatter(LogFormatter(inner or logging.Formatter(), lambda text: guard.latest.text(text)))

    def undo() -> None:
        for handler, inner in changed:
            handler.setFormatter(inner)
    return undo


# -- what was stored before -------------------------------------------------------------------------------------
def _json_cell(red: Redactor, text: str) -> str:
    try:
        return json.dumps(red.value(json.loads(text)), ensure_ascii=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        return red.text(text)


def card_cleaner(guard: Guard | None, program_id: int) -> Callable[[str], str]:
    """For storage.py, before it shortens a stored tool card: of a secret that is cut in two, ``Scrubber`` would not
    recognise the half that stays."""
    red: Redactor | None = None

    def clean(text: str) -> str:
        nonlocal red
        if red is None:                 # once for each batch: it asks the database
            red = guard.of(program_id) if guard is not None else NOTHING
        return _json_cell(red, text) if red.found_in(text) else text
    return clean


def _history_cell(red: Redactor, text: str) -> str:
    try:
        msg = json.loads(text)
    except (ValueError, RecursionError):
        return red.text(text)
    return json.dumps(clean_message(msg, red), ensure_ascii=False, separators=(",", ":")) if isinstance(msg, dict) else text


def _whole_cell(red: Redactor, text: str) -> str:
    return red.whole.text(text)


_ESCAPED = re.compile(r"\[([*?\[])\]")           # how code_rules.exact writes a sign that has a meaning in a pattern


def _rules_cell(red: Redactor, text: str) -> str:
    """Rules of the Code tab: an "always allow" for a command with a secret in it goes, and the command is asked about again.
    One that forbids or asks stays as it is: with a marker in it, it would not fit any more."""
    rules = serialize.loads(text, None)
    if not isinstance(rules, list):
        return text

    def has_one(rule: Any) -> bool:
        if not isinstance(rule, dict) or rule.get("effect") != "allow":
            return False
        pattern = str(rule.get("pattern"))
        return any(red.text(one) != one for one in (pattern, _ESCAPED.sub(r"\1", pattern)))
    kept = [r for r in rules if not has_one(r)]
    return serialize.dumps(kept) if len(kept) < len(rules) else text


# table -> (its key, the column that says which program it belongs to, {column: how})
TABLES: dict[str, tuple[str, str | None, dict[str, Callable[[Redactor, str], str] | None]]] = {
    "messages": ("id", "program_id", {"content": None, "reasoning": None, "tool": _json_cell}),
    "history": ("id", "program_id", {"msg": _history_cell}),
    "runs": ("id", "program_id", {"error": None}),
    "approvals": ("id", "program_id", {"args": _json_cell}),
    "audit": ("id", None, {"detail": None}),
    # The Code tab (code_store.py). Whole files are in code_changes: there "[... cut]" is a text like any other (code_agent._masked).
    "code_sessions": ("id", "program_id", {"title": None, "detail": None, "todos": _json_cell}),
    "code_messages": ("id", "session_id", {"content": None, "reasoning": None, "tool": _json_cell}),
    "code_history": ("id", "session_id", {"msg": _history_cell}),
    "code_rules": ("program_id", "program_id", {"rules": _rules_cell}),
    "code_changes": ("id", "session_id", {"old_text": _whole_cell, "new_text": _whole_cell}),
    # The admin features (admin/). Not the texts of suggestions that are looked for in instructions or put back into them.
    "admin_events": ("id", "program_id", {"title": None, "detail": _json_cell}),
    "admin_jobs": ("id", "program_id", {"title": None, "text": None, "result": None, "error": None}),
    "admin_work": ("id", "program_id", {"title": None, "result": None, "error": None}),
    "admin_trigger_runs": ("id", "program_id", {"what": None, "data": None, "error": None}),
    "admin_suggestions": ("id", "program_id", {"reason": None}),
    "admin_reviews": ("id", "program_id", {"summary": None}),
    "admin_scores": ("id", None, {"results": _json_cell, "error": None}),
}
# Left as they are: the worker would be given the marker. machines.py cleans the text of a job when it ends.
_NOT_YET = {"admin_jobs": "status IN ('queued','sent','running')"}
# How to get from that column to the program.
_PROGRAM = {"program_id": "program_id", "session_id": "(SELECT s.program_id FROM code_sessions s WHERE s.id=session_id)"}


def scrub_rows(db: Any, red_of: Callable[[int | None], Redactor], table: str, after: int) -> int | None:
    """One step. Returns the id to go on after, or None at the end of the table. ``db`` has q, x and tx."""
    key, owner, columns = TABLES[table]
    there = {row["name"] for row in db.q("PRAGMA table_info(%s)" % table)}
    columns = {name: how for name, how in columns.items() if name in there}     # an older copy may not have all of them
    if not columns or not {key, owner or key} <= there:
        return None
    names = ", ".join([key, *([_PROGRAM[owner] + " AS its_program"] if owner else []), *columns])
    wait = "0" if isinstance(db, vault.Copy) else _NOT_YET.get(table, "0")         # in a copy nothing ever ends
    rows = db.q("SELECT %s FROM %s WHERE %s>? AND COALESCE(%s, 0)=0 ORDER BY %s LIMIT ?" % (names, table, key, wait, key), (after, SCRUB_ROWS))
    changes = []
    for row in rows:
        red = red_of(row["its_program"] if owner else None)
        new = {}
        for name, how in columns.items():
            text = row[name]
            if isinstance(text, str) and text and (how is _rules_cell or red.found_in(text)):
                fresh = how(red, text) if how else red.text(text)
                if fresh != text:
                    new[name] = fresh
        if new:
            changes.append((row[key], new))
    if changes:
        with db.tx():
            if isinstance(db, vault.Copy):
                db.texts_changed()
            for rid, new in changes:
                db.x("UPDATE %s SET %s WHERE %s=?" % (table, ", ".join(name + "=?" for name in new), key), (*new.values(), rid))
    return rows[-1][key] if len(rows) == SCRUB_ROWS else None


# A run, a job or a review adds to one of these. Not the recorder and the audit log: every start of the server does that.
_WORK = ("messages", "code_messages", "admin_jobs", "admin_work", "admin_trigger_runs", "admin_reviews")


def work_marks(db: Any) -> list[int]:
    """Other numbers when something has worked, so that texts may have been stored."""
    there = {row["name"] for row in db.q("SELECT name FROM sqlite_master WHERE type='table'")}
    marks = [db.one("SELECT COALESCE(MAX(id), 0) AS n FROM " + table)["n"] if table in there else 0 for table in _WORK]
    open_jobs = db.one("SELECT COUNT(*) AS n FROM admin_jobs WHERE " + _NOT_YET["admin_jobs"])["n"] if "admin_jobs" in there else 0
    return [*marks, open_jobs]


class Scrubber:
    def __init__(self, db: Any, guard: Guard):
        self.db, self.guard = db, guard

    def _where(self) -> dict:
        return serialize.loads(self.db.get_setting(SCRUBBED), {})

    def _stamp(self) -> str:
        """Which secrets, in how many tables: a later version can know more of them. A copy brings along the note of the
        database it was made from, where open jobs were left out (_NOT_YET), so it has one of its own."""
        return "%s/%d%s" % (self.guard.stamp(), len(TABLES), "/copy" if isinstance(self.db, vault.Copy) else "")

    def done(self) -> bool:
        at = self._where()
        return at.get("of") == self._stamp() and at.get("table") is None

    def again(self) -> None:
        """From the beginning, as if a secret had changed."""
        self.db.set_setting(SCRUBBED, "{}")

    async def run(self, stop: Callable[[], bool]) -> bool:
        """Until it is finished, or ``stop`` says that somebody else needs the database. True when nothing is left."""
        tables = list(TABLES)
        while not stop():
            at, stamp = self._where(), self._stamp()
            if at.get("of") != stamp:
                at = {"of": stamp, "table": tables[0], "id": 0}
            if at.get("table") not in tables:
                return True
            following = scrub_rows(self.db, self.guard.of, at["table"], int(at.get("id") or 0))
            if following is None:
                rest = tables[tables.index(at["table"]) + 1:]
                at = {"of": stamp, "table": rest[0] if rest else None, "id": 0}
            else:
                at = {**at, "id": following}
            if at["table"] is None and not self.db.checkpoint():
                return False                    # the old texts are still in the log: the last step is done again
            self.db.set_setting(SCRUBBED, json.dumps(at))
            if at["table"] is None:
                log.info("stored conversations and logs were checked for the values of secrets")
                return True
            await asyncio.sleep(SCRUB_PAUSE_S)
        return False
