"""Append-only audit trail (SPEC 4.3 GET /api/audit)."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable

from . import serialize

log = logging.getLogger("cybertron.audit")

MAX_DETAIL = 4000
KEEP_ROWS = 50000
_PRUNE_EVERY = 500
MAX_HELD = 500


class Audit:
    def __init__(self, db) -> None:
        self.db = db
        self._since_prune = 0
        # admin/: (actor, action, detail, at) of every entry, for the flight recorder, when it is stored.
        self.listener: Callable[[str, str, Any, str], None] | None = None
        self._held: list[tuple[tuple, Any]] | None = None   # a list while storage.py copies the database
        self._lock = threading.Lock()
        self.hide: Callable[[Any], Any] = lambda detail: detail     # takes the values of secrets out (secret_guard.py)

    def hold(self) -> None:
        """Keep new entries in memory until ``release``, so that a failed login or a warning about a program does
        not end the copying of the database. Each one goes to the server's log at once."""
        with self._lock:
            if self._held is None:
                self._held = []

    def release(self) -> None:
        with self._lock:
            held, self._held = self._held or [], None
        for entry, whole in held:
            self._write(entry, whole)

    def _keep(self, entry: tuple, whole: Any) -> bool:
        with self._lock:
            if self._held is None:
                return False
            if len(self._held) < MAX_HELD:
                self._held.append((entry, whole))
                log.info("audit (stored later): %s %s %s %s", *entry)
                return True
        self.release()                  # too many: now they are written, and the copying gives way
        return False

    def log(self, actor: str, action: str, detail: Any = "") -> None:
        """Record one entry. ``actor`` is "user", "program:<slug>" or "system". Never raises."""
        whole = detail              # the flight recorder hides secrets, which it must do before anything is cut
        try:
            detail = self.hide(detail)
            if not isinstance(detail, str):
                detail = json.dumps(detail, ensure_ascii=False, default=str, separators=(",", ":"))
            if len(detail) > MAX_DETAIL:
                detail = detail[:MAX_DETAIL] + "…"
            entry = (serialize.now_iso(), str(actor), str(action), detail)
        except Exception:  # auditing must never break the action being audited
            log.exception("audit entry failed (%s %s)", actor, action)
            return
        if not self._keep(entry, whole):
            self._write(entry, whole)

    def _write(self, entry: tuple, whole: Any) -> None:
        try:
            self.db.x("INSERT INTO audit(at, actor, action, detail) VALUES(?,?,?,?)", entry)
            self._since_prune += 1
            if self._since_prune >= _PRUNE_EVERY:
                self._since_prune = 0
                self.db.x(
                    "DELETE FROM audit WHERE id <= (SELECT MAX(id) FROM audit) - ?", (KEEP_ROWS,)
                )
        except Exception:
            log.exception("audit write failed (%s %s)", entry[1], entry[2])
        if self.listener is not None:
            try:
                self.listener(entry[1], entry[2], whole, entry[0])
            except Exception:
                log.exception("the flight recorder could not take an audit entry (%s)", entry[2])

    def entries(self, limit: int = 200, before: int | None = None, actor: str = "", action: str = "") -> list[dict]:
        """Newest first. ``before``: only older ones than this id. ``action``: this one and everything below
        it, so "team" finds "team.send" too."""
        limit = max(1, min(int(limit), 2000))
        where, params = ["1=1"], []
        if before is not None:
            where.append("id < ?")
            params.append(before)
        if actor:
            where.append("actor = ?")
            params.append(actor)
        if action:
            where.append("(action = ? OR substr(action, 1, ?) = ?)")
            params += [action, len(action) + 1, action + "."]
        rows = self.db.q("SELECT id, at, actor, action, detail FROM audit WHERE %s ORDER BY id DESC LIMIT ?" % " AND ".join(where),
                         (*params, limit))
        return [serialize.audit_entry(r) for r in rows]
