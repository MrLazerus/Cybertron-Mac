"""Append-only audit trail (SPEC 4.3 GET /api/audit)."""

from __future__ import annotations

import json
import logging
from typing import Any

from . import serialize

log = logging.getLogger("cybertron.audit")

MAX_DETAIL = 4000
KEEP_ROWS = 50000
_PRUNE_EVERY = 500


class Audit:
    def __init__(self, db) -> None:
        self.db = db
        self._since_prune = 0

    def log(self, actor: str, action: str, detail: Any = "") -> None:
        """Record one entry. ``actor`` is "user", "program:<slug>" or "system". Never raises."""
        try:
            if not isinstance(detail, str):
                detail = json.dumps(detail, ensure_ascii=False, default=str, separators=(",", ":"))
            if len(detail) > MAX_DETAIL:
                detail = detail[:MAX_DETAIL] + "…"
            self.db.x(
                "INSERT INTO audit(at, actor, action, detail) VALUES(?,?,?,?)",
                (serialize.now_iso(), str(actor), str(action), detail),
            )
            self._since_prune += 1
            if self._since_prune >= _PRUNE_EVERY:
                self._since_prune = 0
                self.db.x(
                    "DELETE FROM audit WHERE id <= (SELECT MAX(id) FROM audit) - ?", (KEEP_ROWS,)
                )
        except Exception:  # auditing must never break the action being audited
            log.exception("audit write failed (%s %s)", actor, action)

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
