"""What is stored, how much of it there is, and what a clean-up may take away (SPEC 4.6, "Storage").

Only functions, used by storage.py and storage_limit.py. ``q`` is ``Database.q`` or ``Reader.q``: a preview counts in
a worker thread, on a connection of its own that cannot write, with the same functions the clean-up uses.

A clean-up has three writes, and no others: empty a picture from a tool, empty a picture the user attached,
shorten the text of a tool card. It deletes no row, because other rows point at it, and because SQLite would give
the number of a deleted message to a new one.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple
from urllib.parse import quote

from . import serialize

WHAT = ("details", "pictures", "attached")      # tool cards, pictures from tools, pictures the user attached
NEWEST_PICTURES = 3                 # runtime.MAX_IMAGES_IN_REQUEST: the model is still shown those
KEEP_CHARS = 200                    # of each long text in a tool card
WORTH_BYTES = 1024                  # a smaller card is left alone
WINDOW = 200                        # messages looked at in one go
MAX_DEPTH = 50

Query = Callable[..., "list[dict]"]


class Stopped(Exception):
    """Somebody has called Reader.stop()."""


class Reader:
    """A connection that cannot write, for a worker thread. ``stop`` may be called from any thread."""

    def __init__(self, path: str):
        self.path = path
        self.stopped = False
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> "Reader":
        conn = sqlite3.connect("file:%s?mode=ro" % quote(self.path), uri=True, isolation_level=None,
                               check_same_thread=False, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.text_factory = lambda raw: raw.decode("utf-8", "replace")      # as in db.py
        with self._lock:
            self._conn = conn
        return self

    def __exit__(self, *exc: object) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()

    def q(self, sql: str, params: Any = ()) -> list[dict]:
        if self.stopped or self._conn is None:
            raise Stopped()
        try:
            return [dict(row) for row in self._conn.execute(sql, tuple(params)).fetchall()]
        except sqlite3.OperationalError:
            if self.stopped:
                raise Stopped() from None
            raise

    def stop(self) -> None:
        self.stopped = True
        with self._lock:
            if self._conn is not None:
                self._conn.interrupt()


# -- sizes -------------------------------------------------------------------------------------
def _bytes(column: str) -> str:
    return "COALESCE(LENGTH(CAST(%s AS BLOB)), 0)" % column


def _sum(q: Query, columns: dict[str, str], table: str, program_id: int) -> dict[str, int]:
    """Sums over the rows of one program, a few thousand at a time: one long query would keep the write-ahead
    file from being emptied. The lengths are taken inside, or SQLite would carry the pictures along."""
    out = dict.fromkeys(columns, 0)
    after = 0
    inner = ", ".join("%s AS %s" % (sql, name) for name, sql in columns.items())
    outer = ", ".join("SUM(%s) AS %s" % (name, name) for name in columns)
    while True:
        row = q("SELECT MAX(id) AS last, %s FROM (SELECT id, %s FROM %s WHERE program_id=? AND id>? ORDER BY id LIMIT 2000)"
                % (outer, inner, table), (program_id, after))[0]
        if row["last"] is None:
            return out
        after = row["last"]
        for name in columns:
            out[name] += row[name] or 0


def program_sizes(q: Query, program_id: int) -> dict[str, int]:
    card = "kind='tool_call' AND tool IS NOT NULL"
    out = _sum(q, {
        "text": "%s + %s" % (_bytes("content"), _bytes("reasoning")),
        "details": "CASE WHEN %s THEN %s ELSE 0 END" % (card, _bytes("tool")),
        "details_count": "CASE WHEN %s THEN 1 ELSE 0 END" % card,
        "pictures": "COALESCE(LENGTH(image), 0)",           # from the head of the row: the picture is not read
        "pictures_count": "image IS NOT NULL",
    }, "messages", program_id)
    out.update(_sum(q, {"attached": "COALESCE(LENGTH(data), 0)", "attached_count": "data IS NOT NULL"},
                    "message_images", program_id))
    out.update(_sum(q, {"mind": _bytes("msg")}, "history", program_id))
    # No index by program here, but there are few: only programs that ask for permission have any.
    out["approvals"] = q("SELECT COALESCE(SUM(%s), 0) AS n FROM approvals WHERE program_id=?" % _bytes("args"), (program_id,))[0]["n"]
    return out


def file_size(path: str | os.PathLike) -> int:
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def folder_size(path: str | os.PathLike, stopped: Callable[[], bool] = lambda: False) -> int:
    total, todo = 0, [str(path)]
    while todo and not stopped():
        try:
            with os.scandir(todo.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            todo.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def copies(data_dir: Path) -> dict[str, int]:
    """The databases that the updater has put aside (vm/cybertron-update)."""
    work = Path(data_dir) / "update"
    return {"previous_bytes": file_size(work / "previous.db"), "replaced_bytes": folder_size(work / "replaced")}


def disk(data_dir: Path) -> dict[str, int | None]:
    try:
        info = os.statvfs(data_dir)
    except OSError:
        return {"free_bytes": None, "total_bytes": None}
    return {"free_bytes": info.f_bavail * info.f_frsize, "total_bytes": info.f_blocks * info.f_frsize}


def measure(reader: Reader, data_dir: Path) -> dict:
    """In a worker thread. The home folders are added by storage.py: only root can look into them."""
    programs = []
    for row in reader.q("SELECT id, slug, name FROM programs ORDER BY COALESCE(position, id), id"):
        folder = Path(data_dir) / "programs" / row["slug"]
        programs.append({
            "id": row["id"], "slug": row["slug"], "name": row["name"] or row["slug"], **program_sizes(reader.q, row["id"]),
            "brain": folder_size(folder / "brain", lambda: reader.stopped),
            "imports": folder_size(folder / "imports", lambda: reader.stopped), "home": None})
    shared = folder_size(Path(data_dir) / "brain", lambda: reader.stopped)
    if reader.stopped:
        raise Stopped()
    return {"at": serialize.now_iso(), "programs": programs, "shared_brain": shared, "homes_error": ""}


# -- the shortened tool card ---------------------------------------------------------------------
def _shorten_text(text: str, day: str) -> str:
    note = "\n[… %s more characters removed to save space on %s]" % (format(len(text) - KEEP_CHARS, ","), day)
    return text[:KEEP_CHARS] + note if len(text) > KEEP_CHARS + len(note) else text


def _shorten_in(value: Any, day: str, lengths: dict[str, int], where: str = "", depth: int = 0) -> Any:
    if isinstance(value, str):
        short = _shorten_text(value, day)
        if short is not value:
            lengths[where[:KEEP_CHARS]] = len(value)
        return short
    if depth >= MAX_DEPTH:
        return value
    if isinstance(value, dict):
        return {key: _shorten_in(item, day, lengths, "%s.%s" % (where, key) if where else str(key), depth + 1)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_shorten_in(item, day, lengths, "%s.%d" % (where, n), depth + 1) for n, item in enumerate(value)]
    return value


def shorten_card(text: str | None, why: str, at: str | None = None) -> str | None:
    """The same card with only the beginning of its long texts; None when it stays as it is. Everything else in
    it stays. ``trimmed`` marks it, and such a card is never shortened again. Never raises."""
    try:
        card = json.loads(text or "")
        if not isinstance(card, dict) or "trimmed" in card or card.get("status") in ("running", "awaiting_approval"):
            return None
        if not isinstance(card.get("args", {}), dict) or not isinstance(card.get("result", ""), str):
            return None
        at = at or serialize.now_iso()
        lengths: dict[str, int] = {}
        out = dict(card)
        if "args" in card:
            out["args"] = _shorten_in(card["args"], at[:10], lengths)
        trimmed: dict[str, Any] = {"at": at, "why": why, "args": lengths}
        if "result" in card:
            out["result"] = _shorten_text(card["result"], at[:10])
            if out["result"] != card["result"]:
                trimmed["result"] = len(card["result"])
        out["trimmed"] = trimmed
        short = serialize.dumps(out)
        return short if len(short.encode("utf-8")) < len((text or "").encode("utf-8")) else None
    except (ValueError, TypeError, RecursionError):        # UnicodeEncodeError is a ValueError
        return None


# -- what a clean-up may touch -------------------------------------------------------------------
class Part(NamedTuple):
    """One kind of thing of one program. Only messages up to ``upto`` are touched. That row is the witness:
    its number, or a lower one, can only be given to a new message after the row itself is gone."""
    what: str
    program_id: int
    upto: int
    created_at: str
    cutoff: str                     # "" for the size limit, which does not go by age
    top_image: int                  # message_images.id is never used again, so this is enough there
    count: int
    bytes: int
    rows: frozenset[int]            # what was counted, and so the only rows that may be changed


class Protected(NamedTuple):
    cards: frozenset[int]           # messages.id
    pictures: frozenset[int]        # messages.id
    attached: frozenset[int]        # message_images.id


def cutoff(days: int, now: datetime | None = None) -> str:
    """In the form of ``messages.created_at``, which sorts as text."""
    at = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    return at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def protected(q: Query, program_id: int) -> Protected:
    """What the program still works with: every picture its working history points at, or that waits to get
    there, the newest pictures, and the cards the user is asked about."""
    pictures = {row["id"] for row in q("SELECT id FROM messages WHERE program_id=? AND image IS NOT NULL ORDER BY id DESC "
                                       "LIMIT ?", (program_id, NEWEST_PICTURES))}
    attached = {row["id"] for row in q("SELECT i.id FROM message_images i JOIN pending_inputs p ON p.message_id=i.message_id "
                                       "WHERE p.program_id=?", (program_id,))}
    for row in q("SELECT msg FROM history WHERE program_id=? AND (msg LIKE '%\"_image%')", (program_id,)):
        msg = serialize.loads(row["msg"], {})
        if isinstance(msg.get("_image_msg"), int):
            pictures.add(msg["_image_msg"])
        for ref in msg.get("_images") if isinstance(msg.get("_images"), list) else []:
            if isinstance(ref, dict) and isinstance(ref.get("id"), int):
                attached.add(ref["id"])
    cards = {row["message_id"] for row in q("SELECT message_id FROM approvals WHERE program_id=? AND status='pending'", (program_id,))}
    return Protected(frozenset(cards), frozenset(pictures), frozenset(attached))


def window(q: Query, program_id: int, after: int, upto: int) -> int | None:
    """The last of the next few messages after ``after``; None when there are no more."""
    return q("SELECT MAX(id) AS last FROM (SELECT id FROM messages WHERE program_id=? AND id>? AND id<=? ORDER BY id LIMIT ?)",
             (program_id, after, upto, WINDOW))[0]["last"]


def candidates(q: Query, what: str, program_id: int, after: int, last: int, top_image: int, keep: Protected,
               why: str = "cleanup", clean: Callable[[str], str] = str) -> Iterator[tuple[int, int, int, str, str]]:
    """(message, row to change, bytes that go, old text, new text) for the messages after ``after`` up to
    ``last``, oldest first. The texts are only there for a tool card. ``clean`` takes the values of secrets out of
    one before it is shortened; a preview, which only counts, does without."""
    if what == "pictures":
        for row in q("SELECT id, LENGTH(image) AS n FROM messages WHERE program_id=? AND id>? AND id<=? AND image IS NOT NULL "
                     "ORDER BY id", (program_id, after, last)):
            if row["id"] not in keep.pictures:
                yield row["id"], row["id"], row["n"] or 0, "", ""
    elif what == "attached":
        for row in q("SELECT id, message_id, LENGTH(data) AS n FROM message_images WHERE message_id>? AND message_id<=? "
                     "AND program_id=? AND id<=? AND data IS NOT NULL ORDER BY message_id, id", (after, last, program_id, top_image)):
            if row["id"] not in keep.attached:
                yield row["message_id"], row["id"], row["n"] or 0, "", ""
    else:
        for row in q("SELECT id, tool FROM messages WHERE program_id=? AND id>? AND id<=? AND kind='tool_call' AND "
                     "LENGTH(CAST(tool AS BLOB))>? ORDER BY id", (program_id, after, last, WORTH_BYTES)):
            if row["id"] in keep.cards:
                continue
            short = shorten_card(clean(row["tool"]), why)
            if short is not None:
                saved = len(row["tool"].encode("utf-8", "replace")) - len(short.encode("utf-8", "replace"))
                yield row["id"], row["id"], saved, row["tool"], short


def change(db: Any, what: str, row_id: int, old: str, new: str) -> bool:
    """The three writes of a clean-up. Call it in a transaction."""
    if what == "pictures":
        return db.x("UPDATE messages SET image=NULL WHERE id=? AND image IS NOT NULL", (row_id,)) > 0
    if what == "attached":
        return db.x("UPDATE message_images SET data=NULL WHERE id=? AND data IS NOT NULL", (row_id,)) > 0
    return db.x("UPDATE messages SET tool=? WHERE id=? AND tool=?", (new, row_id, old)) > 0


def witness_ok(q: Query, part: Part) -> bool:
    row = q("SELECT created_at FROM messages WHERE id=? AND program_id=?", (part.upto, part.program_id))
    return bool(row) and row[0]["created_at"] == part.created_at and (not part.cutoff or part.created_at < part.cutoff)


def plan_by_age(reader: Reader, program_id: int, what: str, before: str) -> Part | None:
    """``upto`` is the newest message that is old enough and has no newer one below it: a new message gets a number
    above all others, but the clock may have been set back. Only messages without a picture are asked for their
    time: it is stored behind the picture, and SQLite would read through all of it."""
    newer = reader.q("SELECT id FROM messages WHERE program_id=? AND image IS NULL AND created_at>=? ORDER BY id LIMIT 1",
                     (program_id, before))
    found = reader.q("SELECT id, created_at FROM messages WHERE program_id=? AND image IS NULL AND created_at<? AND id<? "
                     "ORDER BY id DESC LIMIT 1", (program_id, before, newer[0]["id"] if newer else 2**62))
    if not found:
        return None
    top = reader.q("SELECT COALESCE(MAX(id), 0) AS n FROM message_images WHERE program_id=?", (program_id,))[0]["n"]
    keep = protected(reader.q, program_id)
    upto, after, count, size = found[0]["id"], 0, 0, 0
    rows: set[int] = set()
    while (last := window(reader.q, program_id, after, upto)) is not None:
        for _, row_id, saved, _, _ in candidates(reader.q, what, program_id, after, last, top, keep):
            count, size = count + 1, size + saved
            rows.add(row_id)
        after = last
    return Part(what, program_id, upto, found[0]["created_at"], before, top, count, size, frozenset(rows)) if count else None


def card_total(q: Query, program_id: int, newest: int = 2**62) -> int:
    """Bytes of the tool cards of a program, up to the message ``newest``."""
    total, after = 0, 0
    while True:
        row = q("SELECT MAX(id) AS last, SUM(n) AS n FROM (SELECT id, CASE WHEN kind='tool_call' THEN %s ELSE 0 END AS n "
                "FROM messages WHERE program_id=? AND id>? AND id<=? ORDER BY id LIMIT 2000)" % _bytes("tool"), (program_id, after, newest))[0]
        if row["last"] is None:
            return total
        total, after = total + (row["n"] or 0), row["last"]


def newest_cards_from(q: Query, program_id: int, number: int) -> int:
    """The id of the oldest of the newest ``number`` cards; 0 when there are not more than that."""
    rows = q("SELECT id FROM messages WHERE program_id=? AND kind='tool_call' ORDER BY id DESC LIMIT 1 OFFSET ?", (program_id, number - 1))
    return rows[0]["id"] if rows else 0


def plan_by_size(reader: Reader, program_id: int, limit: int, target: int, newest: int) -> Part | None:
    total = card_total(reader.q, program_id)
    if total <= limit:
        return None
    end = newest_cards_from(reader.q, program_id, newest) - 1
    keep = protected(reader.q, program_id)
    upto = after = count = size = 0
    rows: set[int] = set()
    while total - size > target and (last := window(reader.q, program_id, after, end)) is not None:
        for message_id, _, saved, _, _ in candidates(reader.q, "details", program_id, after, last, 0, keep, "limit"):
            upto, count, size = message_id, count + 1, size + saved
            rows.add(message_id)
            if total - size <= target:
                break
        after = last
    if not count:
        return None
    at = reader.q("SELECT created_at FROM messages WHERE id=?", (upto,))
    return Part("details", program_id, upto, at[0]["created_at"], "", 0, count, size, frozenset(rows)) if at else None
