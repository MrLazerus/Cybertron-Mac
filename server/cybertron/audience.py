"""Audience of shared items (SPEC Deviations "Audience of shared items").

A shared brain file (``brain/shared/<name>``) or a shared resource (``resources.program_id = 0``)
is shared either with every program (the default: no row) or with a chosen list of programs
(a row in ``shared_audience`` whose ``program_ids`` is a JSON list; ``[]`` = nobody).

    get(db, kind, ref)                 -> None (all programs) | [program ids]
    allows(db, kind, ref, program_id)  -> bool
    restricted(db, kind)               -> {ref: set(program ids)} of the items that are not for everyone
    put(db, kind, ref, ids)            -> stores None or a list (validate with ``clean`` first)
    forget(db, kind, ref)              -> the item is gone
    remove_program(db, program_id)     -> the program is gone: out of every list
    reconcile(db)                      -> start-up repair: ids of programs that no longer exist

``kind`` is "brain" (ref = file name) or "resource" (ref = str(resource id)). This module is the
access rule: every place a shared item reaches a program asks it (``allows`` / ``restricted``).
An unreadable row fails closed (nobody).
"""

from __future__ import annotations

import json
from typing import Any, Iterable

BRAIN = "brain"
RESOURCE = "resource"
KINDS = (BRAIN, RESOURCE)
MAX_IDS = 1000


class AudienceError(ValueError):
    """Invalid audience in a request."""


def _parse(raw: Any) -> set[int]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        value = None
    if not isinstance(value, list):
        return set()                    # unreadable: nobody (fail closed)
    return {int(v) for v in value if isinstance(v, int) and not isinstance(v, bool) and v > 0}


def _ref(ref: Any) -> str:
    return str(ref)


def get(db, kind: str, ref: Any) -> list[int] | None:
    row = db.one("SELECT program_ids FROM shared_audience WHERE kind=? AND ref=?", (kind, _ref(ref)))
    if row is None:
        return None
    return sorted(_parse(row["program_ids"]))


def restricted(db, kind: str) -> dict[str, set[int]]:
    return {r["ref"]: _parse(r["program_ids"]) for r in db.q("SELECT ref, program_ids FROM shared_audience WHERE kind=?",
                                                          (kind,))}


def allows(db, kind: str, ref: Any, program_id: int | None) -> bool:
    ids = get(db, kind, ref)
    if ids is None:
        return True
    return bool(program_id) and int(program_id) in ids


def visible(rules: dict[str, set[int]], ref: Any, program_id: int | None) -> bool:
    """``allows`` against a snapshot taken with ``restricted`` (one query for a whole list)."""
    ids = rules.get(_ref(ref))
    if ids is None:
        return True
    return bool(program_id) and int(program_id) in ids


def filter_resources(db, rows: Iterable[dict], program_id: int | None) -> list[dict]:
    """Keep a program's own rows and the shared rows whose audience includes ``program_id``."""
    rules = restricted(db, RESOURCE)
    return [r for r in rows if r.get("program_id") or visible(rules, r["id"], program_id)]


def clean(db, raw: Any) -> list[int] | None:
    """Validate an audience from a request: ``None`` = every program, else a list of existing
    program ids (duplicates dropped, sorted). Raises AudienceError."""
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) > MAX_IDS:
        raise AudienceError("audience must be null (every program) or a list of program ids")
    ids: set[int] = set()
    for value in raw:
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise AudienceError("audience must be null (every program) or a list of program ids")
        ids.add(value)
    if ids:
        known = {r["id"] for r in db.q("SELECT id FROM programs")}
        unknown = sorted(ids - known)
        if unknown:
            raise AudienceError("No such program: %s" % ", ".join(map(str, unknown)))
    return sorted(ids)


def put(db, kind: str, ref: Any, ids: list[int] | None) -> None:
    if kind not in KINDS:
        raise AudienceError("unknown kind")
    if ids is None:
        db.x("DELETE FROM shared_audience WHERE kind=? AND ref=?", (kind, _ref(ref)))
        return
    db.x("INSERT INTO shared_audience(kind, ref, program_ids) VALUES(?,?,?) "
         "ON CONFLICT(kind, ref) DO UPDATE SET program_ids=excluded.program_ids",
         (kind, _ref(ref), json.dumps(sorted({int(i) for i in ids}))))


def forget(db, kind: str, ref: Any) -> None:
    db.x("DELETE FROM shared_audience WHERE kind=? AND ref=?", (kind, _ref(ref)))


def remove_program(db, program_id: int) -> None:
    """Take a deleted program out of every audience (call inside the delete transaction: an id
    can be given to the next program created)."""
    for row in db.q("SELECT kind, ref, program_ids FROM shared_audience"):
        ids = _parse(row["program_ids"])
        if int(program_id) in ids:
            ids.discard(int(program_id))
            db.x("UPDATE shared_audience SET program_ids=? WHERE kind=? AND ref=?",
                 (json.dumps(sorted(ids)), row["kind"], row["ref"]))


def reconcile(db) -> None:
    """Drop ids of programs that no longer exist and rows of shared resources that are gone
    (a database edited by hand or restored from parts)."""
    known = {r["id"] for r in db.q("SELECT id FROM programs")}
    shared = {str(r["id"]) for r in db.q("SELECT id FROM resources WHERE program_id=0")}
    for row in db.q("SELECT kind, ref, program_ids FROM shared_audience"):
        if row["kind"] == RESOURCE and row["ref"] not in shared:
            db.x("DELETE FROM shared_audience WHERE kind=? AND ref=?", (row["kind"], row["ref"]))
            continue
        ids = _parse(row["program_ids"])
        kept = ids & known
        if kept != ids or not isinstance(_safe_list(row["program_ids"]), list):
            db.x("UPDATE shared_audience SET program_ids=? WHERE kind=? AND ref=?",
                 (json.dumps(sorted(kept)), row["kind"], row["ref"]))


def _safe_list(raw: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return None

