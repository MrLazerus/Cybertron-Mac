"""The organisation of the programs: units, members, managers, rules, confirmations (SPEC Deviations
"Program teams"). ``team_policy.py`` decides who may send what to whom; this module reads and writes
what it decides on.

* Only the user changes any of it, through ``/api/teams`` (api_teams.py). No program sees it, and no
  messages exist yet: ``UI_AVAILABLE`` keeps the switch off until there is a page that shows them.
* ``load(db)`` never fails on a damaged row. It names it in ``Org.problems``, and the policy then says
  no to everything until the user has deleted or changed that row.
* No table here refers to another one in the SQL sense: an older version, which knows none of them,
  must be able to delete a program. ``reconcile`` cleans up after it at the next start.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from typing import Any, Iterable

from cybertron_common.toolspecs import TOOL_CLASS

from . import audience, serialize
from . import team_policy as policy
from .api_util import ApiError, as_bool, as_int, as_str
from .team_policy import ALLOW, DENY, PROGRAM, UNIT, Org, Policy, Program, Reach, Rule, Unit

log = logging.getLogger("cybertron.teams")

# Is there a page where the user can see and stop messages? Until then they cannot be switched on,
# whatever the database says. There is deliberately no setting and no environment variable for it.
UI_AVAILABLE = False

MAX_UNITS = 64
MAX_LEVELS = 5
MAX_RULES = 500             # without the rules that forbid everything: a cut must always be possible
MAX_CHANGES = 200
MAX_PROGRAMS = 64           # as in programs.py, which imports this module
MAX_PAIRS = MAX_PROGRAMS * (MAX_PROGRAMS - 1) // 2
STARTER_UNITS = ("R&D", "Marketing", "Accounting", "Coding", "Sales", "Support", "Feature requests")
ALL_KINDS = "*"             # how team_rules.kinds says "everything, also kinds added later"

KEY_ENABLED, KEY_REVISION, KEY_LIMITS = "team_enabled", "team_revision", "team_limits"
# Limits for messages: name -> (default, lowest, highest). Stored and shown from now on; they take
# effect with the messages themselves.
LIMITS = {
    "hops": (8, 1, 20),
    "chain_messages": (40, 2, 200),
    "chain_messages_per_program": (20, 1, 200),
    "messages_per_hour_per_link": (12, 1, 120),
    "messages_per_hour_per_program": (40, 1, 400),
    "waiting_requests": (20, 1, 100),
    "waiting_requests_per_sender": (5, 1, 100),
    "unread_notes_per_sender": (5, 1, 50),
    "escalations_per_hour": (6, 1, 60),
    "parallel_runs": (3, 1, 16),
    "model_calls_per_run": (40, 5, 500),
    "runs_per_hour": (40, 1, 1000),
    "runs_per_day": (200, 1, 5000),
    "model_calls_per_day": (2000, 5, 50000),
    "share_percent": (50, 1, 100),
    "user_wait_hours": (24, 1, 168),
    "open_hours": (24, 1, 168),
    "finish_days": (7, 1, 30),
    "subject_chars": (200, 20, 500),
    "text_chars": (8000, 200, 16000),
}
# "Always allow" for these does not turn an asking program into one that acts on its own.
_TALKING_TOOLS = frozenset({"team_send", "team_reply"})


class _Preview(Exception):
    """Leaves the transaction of a preview, so that nothing of it is saved."""


# =============================================================================================
# reading
# =============================================================================================
def _int(value: Any) -> int | None:
    """An id or a limit: a whole number above 0 that SQLite can hold."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**63 else None


def acts(tool: str) -> bool:
    """Would this tool ask in "ask" mode, and so act without asking once it is always allowed?"""
    from .runtime import APPROVAL_EXEMPT, APPROVAL_SERVER_TOOLS, MCP_PREFIX     # late: the runtime is the larger half

    if tool in _TALKING_TOOLS:
        return False
    return (tool.startswith(MCP_PREFIX) or tool in APPROVAL_SERVER_TOOLS
            or (TOOL_CLASS.get(tool) in ("write", "screen") and tool not in APPROVAL_EXEMPT))


def _approval(row: dict) -> str:
    mode = str(row.get("approval_mode") or "auto")
    if mode == "ask" and any(isinstance(t, str) and acts(t) for t in serialize.loads(row.get("allowed_tools"), [])):
        return "auto"
    return mode


def _programs(db) -> dict[int, Program]:
    """Every program with its reach."""
    rows = db.q("SELECT id, slug, name, created_at, provider_id, approval_mode, allowed_tools, allow_sudo, "
                "allow_internet, local_network FROM programs ORDER BY id")
    providers = db.q("SELECT id, protocol, base_url, is_default FROM providers ORDER BY id")
    by_id = {p["id"]: p for p in providers}
    # The same choice as Runtime._provider_for: its own, else the default, else the first.
    fallback = next((p for p in providers if p["is_default"] == 1), providers[0] if providers else None)
    servers = []
    for row in db.q("SELECT id, program_id, mcp FROM resources WHERE kind='mcp' ORDER BY id"):
        cfg = serialize.loads(row["mcp"], {})
        # HTTP servers are contacted by the control server, so they work with internet off. A command
        # server runs as the program itself and reaches what the program reaches. Like mcp.py:
        # everything that is not a command server is an HTTP server.
        if cfg.get("transport") != "stdio" and cfg.get("enabled") is not False:
            servers.append((row["id"], row["program_id"], str(cfg.get("url") or "")))
    rules = audience.restricted(db, audience.RESOURCE)
    out = {}
    for row in rows:
        provider = by_id.get(row["provider_id"]) or fallback
        out[row["id"]] = Program(
            id=row["id"], slug=row["slug"] or "", name=row["name"] or row["slug"] or "", created_at=row["created_at"],
            reach=Reach(
                internet=bool(row["allow_internet"]), sudo=bool(row["allow_sudo"]),
                local_network=tuple(sorted(set(serialize.local_network(row)))),
                mcp=tuple(sorted({url for rid, owner, url in servers
                                  if owner == row["id"] or (not owner and audience.visible(rules, rid, row["id"]))})),
                approval=_approval(row),
                provider=(provider["protocol"] or "openai", provider["base_url"] or "") if provider else ("", "")))
    return out


def _units(db, programs: dict[int, Program], problems: list[str]) -> dict[int, Unit]:
    rows = {r["id"]: r for r in db.q("SELECT id, parent_id, name, purpose, manager_id, template, position "
                                     "FROM team_units ORDER BY position, id")}
    members: dict[int, list[int]] = {unit_id: [] for unit_id in rows}
    for row in db.q("SELECT unit_id, program_id FROM team_members ORDER BY unit_id, program_id"):
        if row["unit_id"] in rows and row["program_id"] in programs:
            members[row["unit_id"]].append(row["program_id"])
        else:
            problems.append("A member of a unit cannot be read (unit %s, program %s)." % (row["unit_id"], row["program_id"]))
    units = {}
    for unit_id, row in rows.items():
        name = str(row["name"] or "")
        if (row["template"] not in policy.TEMPLATES or (row["parent_id"] is not None and row["parent_id"] not in rows)
                or (row["manager_id"] is not None and row["manager_id"] not in programs)):
            problems.append('The unit "%s" cannot be read.' % name)
        units[unit_id] = Unit(
            id=unit_id, name=name, purpose=str(row["purpose"] or ""), template=str(row["template"]),
            parent_id=row["parent_id"] if row["parent_id"] in rows else None,
            manager_id=row["manager_id"] if row["manager_id"] in programs else None,
            members=tuple(members[unit_id]), position=row["position"] if isinstance(row["position"], int) else 0)
    return units


def _stored_kinds(effect: str, raw: Any) -> tuple[str, ...] | None:
    """The kinds of a stored rule, or None when this version cannot read them."""
    if raw == ALL_KINDS:
        return policy.KINDS if effect == DENY else None
    kinds = serialize.loads(raw, []) if isinstance(raw, str) else []
    known = policy.KINDS if effect == DENY else policy.SENDABLE
    if not kinds or any(not isinstance(k, str) or k not in known for k in kinds):
        return None
    return tuple(k for k in known if k in kinds)


def _rule(row: dict, programs: dict[int, Program], units: dict[int, Unit]) -> Rule | None:
    if row["effect"] not in policy.EFFECTS:
        return None
    subjects = []
    for end in ("from", "to"):
        kind, ref = row[end + "_kind"], row[end + "_id"]
        if kind not in policy.SUBJECTS or ref not in (programs if kind == PROGRAM else units):
            return None
        subjects.append((kind, ref))
    kinds = _stored_kinds(row["effect"], row["kinds"])
    if kinds is None:
        return None
    return Rule(id=row["id"], effect=row["effect"], source=subjects[0], target=subjects[1], kinds=kinds,
                created_at=row["created_at"])


def _rule_rows(db) -> list[dict]:
    return db.q("SELECT id, effect, from_kind, from_id, to_kind, to_id, kinds, created_at FROM team_rules ORDER BY id")


def stored_limits(db) -> dict[str, int] | None:
    """The limits the user has changed; None when they cannot be read."""
    raw = db.get_setting(KEY_LIMITS)
    if raw is None:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    for name, number in value.items():
        if name in LIMITS and (_int(number) is None or not LIMITS[name][1] <= number <= LIMITS[name][2]):
            return None
    return {name: value[name] for name in LIMITS if name in value}


def enabled(db) -> bool:
    """Is messaging on? Never while there is no page for it, whatever is stored."""
    return UI_AVAILABLE and db.get_setting(KEY_ENABLED) == "1"


def revision(db) -> int:
    try:
        return int(db.get_setting(KEY_REVISION) or 0)
    except ValueError:
        return 0


def load(db) -> Org:
    """The whole organisation. Nothing is guessed: what cannot be read is named in ``problems``."""
    problems: list[str] = []
    programs = _programs(db)
    units = _units(db, programs, problems)
    rules = []
    for row in _rule_rows(db):
        rule = _rule(row, programs, units)
        if rule is None:
            problems.append("Rule %s cannot be read." % row["id"])
        else:
            rules.append(rule)
    if stored_limits(db) is None:
        problems.append("The limits cannot be read.")
    org = Org(programs=programs, units=units, rules=rules, enabled=enabled(db), problems=problems)
    if policy.unit_loop(org) is not None:
        problems.append("Some units are part of each other.")
    if policy.manager_loop(org) is not None:
        problems.append("Some programs manage each other.")
    for row in db.q("SELECT low_id, high_id, fingerprint, confirmed_at FROM team_reach"):
        # A confirmation that cannot be read is none, which is the safe side; the next start deletes it.
        if _int(row["low_id"]) and _int(row["high_id"]) and row["low_id"] < row["high_id"]:
            org.confirmed[(row["low_id"], row["high_id"])] = (str(row["fingerprint"] or ""), str(row["confirmed_at"] or ""))
    return org


# =============================================================================================
# programs that come and go (called inside the transaction that creates or deletes the program)
# =============================================================================================
def _raise_revision(db) -> None:
    db.x("INSERT INTO settings(key, value) VALUES(?, '1') "
         "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1", (KEY_REVISION,))


def add_program(db, program_id: int, slug: str, created_at: str | None) -> None:
    """Note which program this id means: SQLite can give the id of a deleted program out again."""
    db.x("INSERT OR REPLACE INTO team_programs(program_id, slug, created_at) VALUES(?,?,?)", (program_id, slug, created_at))


def remove_program(db, program_id: int) -> None:
    """Take a program out of everything here. The next program with its id must inherit nothing."""
    db.x("DELETE FROM team_programs WHERE program_id=?", (program_id,))
    db.x("DELETE FROM team_members WHERE program_id=?", (program_id,))
    db.x("UPDATE team_units SET manager_id=NULL WHERE manager_id=?", (program_id,))
    db.x("DELETE FROM team_rules WHERE (from_kind=? AND from_id=?) OR (to_kind=? AND to_id=?)",
         (PROGRAM, program_id, PROGRAM, program_id))
    db.x("DELETE FROM team_reach WHERE low_id=? OR high_id=?", (program_id, program_id))
    _raise_revision(db)


def reconcile(db) -> None:
    """Start-up: an older version may have created and deleted programs without knowing these tables.
    What was written for a program that is gone is removed, also when its id now belongs to another
    one (different slug or creation time). Age alone never removes anything."""
    # Rows that mean nobody, or a unit that does not exist. No request could name all of these.
    db.x("DELETE FROM team_members WHERE typeof(program_id) != 'integer' OR typeof(unit_id) != 'integer' "
         "OR unit_id NOT IN (SELECT id FROM team_units)")
    db.x("DELETE FROM team_reach WHERE typeof(low_id) != 'integer' OR typeof(high_id) != 'integer' OR low_id >= high_id")
    # SELECT *: this runs on whatever an older version left, and a start must not fail over one column.
    programs = {r["id"]: (r["slug"], r.get("created_at")) for r in db.q("SELECT * FROM programs")}
    noted = {r["program_id"]: (r["slug"], r["created_at"])
             for r in db.q("SELECT program_id, slug, created_at FROM team_programs")}
    # Only whole numbers mean a program. A rule or a manager with anything else there stays: it cannot be
    # read, so nothing is allowed until the user has dealt with it. It could be a rule that forbids.
    used = {r["id"] for r in db.q(
        "SELECT program_id AS id FROM team_members UNION SELECT manager_id FROM team_units WHERE typeof(manager_id)='integer' "
        "UNION SELECT from_id FROM team_rules WHERE from_kind='program' AND typeof(from_id)='integer' "
        "UNION SELECT to_id FROM team_rules WHERE to_kind='program' AND typeof(to_id)='integer' "
        "UNION SELECT low_id FROM team_reach UNION SELECT high_id FROM team_reach")}
    same = {program_id for program_id, who in noted.items() if programs.get(program_id) == who}
    for program_id in (used | set(noted)) - same:
        remove_program(db, program_id)
    for program_id, (slug, created_at) in programs.items():
        if program_id not in same:
            add_program(db, program_id, slug, created_at)


# =============================================================================================
# changes
# =============================================================================================
_JOINERS = "\u200c\u200d"      # invisible, but some scripts and emoji need them
# Control and format characters and halves of a pair. Not every "C": "unassigned" are also the emoji
# that are newer than this Python.
_UNSEEN = ("Cc", "Cf", "Cs")


def _line(data: dict, key: str, max_len: int, required: bool = False) -> str:
    """One line of text: names and purposes are shown inside sentences of the server. Characters
    that nobody sees are left out; some of them turn the order of the text around them."""
    text = " ".join(as_str(data, key, max_len=max_len, required=required).split())
    text = " ".join("".join(c for c in text if c in _JOINERS or unicodedata.category(c) not in _UNSEEN).split())
    if required and not text.strip(_JOINERS + " "):
        raise ApiError(400, f"{key} is required")
    return text


def _need_id(data: dict, key: str) -> int:
    value = _int(data.get(key))
    if value is None:
        raise ApiError(400, f"{key} must be an id")
    return value


def _pair_of(data: dict) -> tuple[int, int]:
    ids = data.get("program_ids")
    if not isinstance(ids, list) or len(ids) != 2 or None in (_int(ids[0]), _int(ids[1])) or ids[0] == ids[1]:
        raise ApiError(400, "program_ids must be the ids of two programs")
    return policy.pair(ids[0], ids[1])


class _Batch:
    """Carries out the changes of one request, inside one transaction that the caller opened."""

    def __init__(self, db):
        self.db = db
        self.now = serialize.now_iso()
        self.done: list[tuple[str, dict]] = []              # (audit action, detail) of what really changed
        self.created: dict[str, list[int]] = {"unit_ids": [], "rule_ids": []}
        self.structure = False                              # units, members or managers changed
        self.actions = {
            "unit.add": self.unit_add, "unit.update": self.unit_update, "unit.delete": self.unit_delete,
            "unit.starter": self.unit_starter, "member.add": self.member_add, "member.remove": self.member_remove,
            "rule.add": self.rule_add, "rule.delete": self.rule_delete, "cut": self.cut,
            "confirmation.revoke": self.confirmation_revoke,
        }

    def apply(self, change: Any) -> None:
        action = self.actions.get(change.get("op")) if isinstance(change, dict) and isinstance(change.get("op"), str) else None
        if action is None:
            raise ApiError(400, "each change needs an op: " + ", ".join(self.actions))
        action(change)

    def _note(self, op: str, detail: dict, action: str = "team.change") -> None:
        self.done.append((action, {"op": op, **detail}))

    # -- rows -------------------------------------------------------------------------------------
    def _unit(self, unit_id: int) -> dict:
        row = self.db.one("SELECT * FROM team_units WHERE id=?", (unit_id,))
        if row is None:
            raise ApiError(404, "No such unit")
        return row

    def _program(self, program_id: int) -> dict:
        row = self.db.one("SELECT id, slug FROM programs WHERE id=?", (program_id,))
        if row is None:
            raise ApiError(404, "No such program")
        return row

    def _name(self, kind: Any, ref: Any) -> str | None:
        """The slug or the unit name for the audit log; None when there is no such program or unit."""
        sql = {PROGRAM: "SELECT slug AS name FROM programs WHERE id=?", UNIT: "SELECT name FROM team_units WHERE id=?"}.get(kind)
        row = self.db.one(sql, (ref,)) if sql else None
        return row["name"] if row else None

    def _optional(self, data: dict, key: str, find) -> int | None:
        """An id or null; the row must exist."""
        if data.get(key) is None:
            return None
        return find(_need_id(data, key))["id"]

    def _subject(self, data: dict, key: str) -> tuple[str, int, str]:
        """(program | unit, id, its slug or name for the audit log)"""
        value = data.get(key)
        if not isinstance(value, dict) or value.get("kind") not in policy.SUBJECTS:
            raise ApiError(400, f'{key} must be {{"kind": "program" or "unit", "id": id}}')
        row = (self._program if value["kind"] == PROGRAM else self._unit)(_need_id(value, "id"))
        return value["kind"], row["id"], row["slug"] if value["kind"] == PROGRAM else row["name"]

    # -- units ------------------------------------------------------------------------------------
    @staticmethod
    def _template(data: dict) -> str:
        value = data.get("template", policy.DEFAULT_TEMPLATE)
        if not isinstance(value, str) or value not in policy.TEMPLATES:
            raise ApiError(400, "template must be one of: " + ", ".join(policy.TEMPLATES))
        return value

    def _add_unit(self, name: str, purpose: str = "", parent_id: int | None = None, manager_id: int | None = None,
                  template: str = policy.DEFAULT_TEMPLATE) -> int:
        if self.db.one("SELECT COUNT(*) AS n FROM team_units")["n"] >= MAX_UNITS:
            raise ApiError(409, f"There can be at most {MAX_UNITS} units", code="limit_reached")
        place = self.db.one("SELECT COALESCE(MAX(position), 0) + 1 AS n FROM team_units WHERE parent_id IS ?", (parent_id,))["n"]
        unit_id = self.db.x(
            "INSERT INTO team_units(parent_id, name, purpose, manager_id, template, paused, position, created_at) "
            "VALUES(?,?,?,?,?,0,?,?)", (parent_id, name, purpose, manager_id, template, place, self.now))
        self.created["unit_ids"].append(unit_id)
        self.structure = True
        self._note("unit.add", {"id": unit_id, "name": name, "parent_id": parent_id, "manager_id": manager_id,
                                "template": template})
        return unit_id

    def unit_add(self, data: dict) -> None:
        members = data.get("member_ids") or []
        if not isinstance(members, list) or len(members) > MAX_PROGRAMS or any(_int(m) is None for m in members):
            raise ApiError(400, f"member_ids must be a list of at most {MAX_PROGRAMS} program ids")
        unit_id = self._add_unit(
            _line(data, "name", 60, required=True), _line(data, "purpose", 400),
            self._optional(data, "parent_id", self._unit), self._optional(data, "manager_id", self._program),
            self._template(data))
        for program_id in members:
            self.member_add({"unit_id": unit_id, "program_id": program_id})

    def unit_starter(self, data: dict) -> None:
        """The units most companies start with, empty. What is there already is left alone."""
        there = {str(r["name"]).casefold() for r in self.db.q("SELECT name FROM team_units WHERE parent_id IS NULL")}
        for name in STARTER_UNITS:
            if name.casefold() not in there:
                self._add_unit(name)

    def unit_update(self, data: dict) -> None:
        row = self._unit(_need_id(data, "id"))
        new: dict[str, Any] = {}
        if "name" in data:
            new["name"] = _line(data, "name", 60, required=True)
        if "purpose" in data:
            new["purpose"] = _line(data, "purpose", 400)
        if "parent_id" in data:
            new["parent_id"] = self._optional(data, "parent_id", self._unit)
        if "manager_id" in data:
            new["manager_id"] = self._optional(data, "manager_id", self._program)
        if "template" in data:
            new["template"] = self._template(data)
        if "position" in data:
            new["position"] = as_int(data, "position", 0, 0, 10_000)
        if not new:
            raise ApiError(400, "Nothing to change: send name, purpose, parent_id, manager_id, template or position")
        new = {k: v for k, v in new.items() if row[k] != v}
        if not new:
            return
        self.db.x("UPDATE team_units SET %s WHERE id=?" % ", ".join(f"{k}=?" for k in new), (*new.values(), row["id"]))
        self.structure = self.structure or bool({"parent_id", "manager_id"} & set(new))
        # The purpose is free text, so the log only says that it changed.
        self._note("unit.update", {"id": row["id"], "name": row["name"],
                                   "to": {k: v for k, v in new.items() if k != "purpose"}, "fields": sorted(new)})

    def unit_delete(self, data: dict) -> None:
        row = self._unit(_need_id(data, "id"))
        if self.db.one("SELECT id FROM team_units WHERE parent_id=? LIMIT 1", (row["id"],)):
            raise ApiError(409, 'The unit "%s" has units below it. Move or delete those first.' % row["name"],
                           code="unit_not_empty")
        self.db.x("DELETE FROM team_members WHERE unit_id=?", (row["id"],))
        rules = self.db.x("DELETE FROM team_rules WHERE (from_kind=? AND from_id=?) OR (to_kind=? AND to_id=?)",
                          (UNIT, row["id"], UNIT, row["id"]))
        self.db.x("DELETE FROM team_units WHERE id=?", (row["id"],))
        self.structure = True
        self._note("unit.delete", {"id": row["id"], "name": row["name"], "rules_deleted": rules})

    def member_add(self, data: dict) -> None:
        unit, program = self._unit(_need_id(data, "unit_id")), self._program(_need_id(data, "program_id"))
        ids = (unit["id"], program["id"])
        if self.db.one("SELECT 1 AS n FROM team_members WHERE unit_id=? AND program_id=?", ids) is None:
            self.db.x("INSERT INTO team_members(unit_id, program_id) VALUES(?,?)", ids)
            self.structure = True
            self._note("member.add", {"unit_id": unit["id"], "unit": unit["name"], "slug": program["slug"]})

    def member_remove(self, data: dict) -> None:
        unit_id, program_id = _need_id(data, "unit_id"), _need_id(data, "program_id")
        if self.db.x("DELETE FROM team_members WHERE unit_id=? AND program_id=?", (unit_id, program_id)):
            self.structure = True
            # The names can be missing: a row without its unit or program must go too, or nothing can be read.
            self._note("member.remove", {"unit_id": unit_id, "unit": self._name(UNIT, unit_id),
                                         "slug": self._name(PROGRAM, program_id)})
        else:
            self._unit(unit_id)
            self._program(program_id)

    # -- rules ------------------------------------------------------------------------------------
    @staticmethod
    def _kinds(data: dict, effect: str) -> str:
        """What team_rules.kinds gets. A deny rule without kinds covers everything."""
        raw = data.get("kinds")
        if raw is None and effect == DENY:
            return ALL_KINDS
        known = policy.KINDS if effect == DENY else policy.SENDABLE
        if not isinstance(raw, list) or not raw or any(not isinstance(k, str) or k not in known for k in raw):
            raise ApiError(400, "kinds must list one or more of: " + ", ".join(known))
        if effect == DENY and set(raw) == set(known):
            return ALL_KINDS
        return serialize.dumps([k for k in known if k in raw])

    def _add_rule(self, effect: str, source: tuple[str, int, str], target: tuple[str, int, str], kinds: str) -> bool:
        values = (effect, source[0], source[1], target[0], target[1], kinds)
        if self.db.one("SELECT id FROM team_rules WHERE effect=? AND from_kind=? AND from_id=? AND to_kind=? AND to_id=? "
                       "AND kinds=?", values):
            return False
        if (kinds != ALL_KINDS and self.db.one("SELECT COUNT(*) AS n FROM team_rules WHERE kinds IS NOT ?",
                                               (ALL_KINDS,))["n"] >= MAX_RULES):
            raise ApiError(409, f"There can be at most {MAX_RULES} rules", code="limit_reached")
        self.created["rule_ids"].append(self.db.x(
            "INSERT INTO team_rules(effect, from_kind, from_id, to_kind, to_id, kinds, created_at) VALUES(?,?,?,?,?,?,?)",
            (*values, self.now)))
        return True

    def rule_add(self, data: dict) -> None:
        effect = data.get("effect")
        if effect not in policy.EFFECTS:
            raise ApiError(400, "effect must be allow or deny")
        source, target = self._subject(data, "from"), self._subject(data, "to")
        if source[:2] == target[:2] and source[0] == PROGRAM:
            raise ApiError(400, "A rule needs two different programs")
        kinds = self._kinds(data, effect)
        if self._add_rule(effect, source, target, kinds):
            self._note("rule.add", {"id": self.created["rule_ids"][-1], "effect": effect,
                                    "from": {source[0]: source[2], "id": source[1]},
                                    "to": {target[0]: target[2], "id": target[1]},
                                    "kinds": "all" if kinds == ALL_KINDS else json.loads(kinds)})

    def rule_delete(self, data: dict) -> None:
        rule_id = _need_id(data, "id")
        row = self.db.one("SELECT * FROM team_rules WHERE id=?", (rule_id,))
        if row is None:
            raise ApiError(404, "No such rule")
        self.db.x("DELETE FROM team_rules WHERE id=?", (rule_id,))
        # As in rule.add. It can be a rule that could not be read, so nothing is taken for granted.
        ends = {end: {str(row[end + "_kind"]): self._name(row[end + "_kind"], row[end + "_id"]), "id": row[end + "_id"]}
                for end in ("from", "to")}
        self._note("rule.delete", {"id": rule_id, "effect": row["effect"], **ends,
                                   "kinds": "all" if row["kinds"] == ALL_KINDS else serialize.loads(row["kinds"], [])})

    def cut(self, data: dict) -> None:
        """Forbid everything between two sides, in both directions."""
        one, two = self._subject(data, "from"), self._subject(data, "to")
        if one[:2] == two[:2]:
            raise ApiError(400, "A cut needs two different sides")
        first = len(self.created["rule_ids"])
        self._add_rule(DENY, one, two, ALL_KINDS)
        self._add_rule(DENY, two, one, ALL_KINDS)
        if len(self.created["rule_ids"]) > first:
            self._note("cut", {"between": [{one[0]: one[2], "id": one[1]}, {two[0]: two[2], "id": two[1]}],
                               "rule_ids": self.created["rule_ids"][first:]}, action="team.cut")

    def confirmation_revoke(self, data: dict) -> None:
        low, high = _pair_of(data)
        slugs = [self._program(low)["slug"], self._program(high)["slug"]]
        if not self.db.x("UPDATE team_reach SET confirmed_at=NULL WHERE low_id=? AND high_id=? "
                         "AND COALESCE(confirmed_at, '') != ''", (low, high)):
            raise ApiError(404, "There is no confirmation for these two programs")
        self._note("confirmation.revoke", {"program_ids": [low, high], "slugs": slugs})


def _check_structure(org: Org) -> None:
    """ApiError when the units or the managers of a saved organisation would not make sense."""
    unit = policy.unit_loop(org)
    if unit is not None:
        raise ApiError(409, 'The unit "%s" would be part of itself' % unit.name, code="unit_loop")
    if any((policy.unit_level(org, u) or 0) > MAX_LEVELS for u in org.units.values()):
        raise ApiError(409, f"Units can be at most {MAX_LEVELS} levels deep", code="limit_reached")
    loop = policy.manager_loop(org)
    if loop is not None:
        raise ApiError(409, "%s would manage each other" % " and ".join(org.programs[p].name for p in loop),
                       code="manager_loop")


# =============================================================================================
# the service (ctx.teams)
# =============================================================================================
class TeamService:
    """What the routes, the program service and the state object use. All of it is synchronous, so
    nothing else can happen between reading the organisation and writing it."""

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._access: dict[int, tuple] = {}         # per program: what links depend on, as of the last refresh
        self._mark: tuple | None = None             # what open pages know; None: nothing yet
        self.refresh()                              # also tidies up after an older version, like ``reconcile``

    # -- reading ----------------------------------------------------------------------------------
    def _current(self) -> tuple[tuple, int]:
        """(everything GET /api/teams shows that can change without a request to it, needs_you).
        Cheap while nothing is set up, because every program update comes through here."""
        db = self.ctx.db
        if not db.one("SELECT 1 AS n WHERE EXISTS(SELECT 1 FROM team_units) OR EXISTS(SELECT 1 FROM team_members) "
                      "OR EXISTS(SELECT 1 FROM team_rules) OR EXISTS(SELECT 1 FROM team_reach)") and stored_limits(db) is not None:
            return (revision(db), enabled(db), 0), 0
        org = load(db)
        rules = Policy(org)
        waiting = [(pair, self._is_lapsed(org, pair), self._fingerprint(org, pair)) for pair in rules.waiting()]
        given = [(pair, self._is_confirmed(org, pair)) for pair, (_, at) in sorted(org.confirmed.items()) if at]
        needs_you = sum(1 for _, lapsed, _ in waiting if lapsed) + bool(org.problems)
        return (revision(db), org.enabled, needs_you, waiting, given, org.problems), needs_you

    @staticmethod
    def _fingerprint(org: Org, pair: tuple[int, int]) -> str:
        return policy.fingerprint(org.programs[pair[0]], org.programs[pair[1]])

    @staticmethod
    def _is_lapsed(org: Org, pair: tuple[int, int]) -> bool:
        """For a pair that waits: was it open until a setting changed? When a change to the organisation
        made it wait, the user saw that in the preview, and ``_ask`` noted it with an empty date."""
        stored = org.confirmed.get(pair)
        return stored is None or bool(stored[1])

    def _is_confirmed(self, org: Org, pair: tuple[int, int]) -> bool:
        """Confirmed by the user, and for what the two can get at now."""
        shown, at = org.confirmed.get(pair, ("", ""))
        return bool(at) and pair[0] in org.programs and pair[1] in org.programs and shown == self._fingerprint(org, pair)

    def summary(self) -> dict:
        """The ``teams`` part of GET /api/state. Never raises: a fault here must not hide everything else
        that is shown there, such as the button that stops a program."""
        try:
            return {"enabled": enabled(self.ctx.db), "needs_you": self._current()[1]}
        except Exception:
            log.exception("could not read the teams")
            return {"enabled": False, "needs_you": 1}

    def organisation(self) -> dict:
        """GET /api/teams."""
        db = self.ctx.db
        org = load(db)
        rules = Policy(org)
        readable = {rule.id: rule for rule in org.rules}
        return {
            "revision": revision(db), "enabled": org.enabled, "available": UI_AVAILABLE,
            "problem": " ".join(org.problems[:5]) or None, "needs_you": self._current()[1],
            "units": [{
                "id": u.id, "parent_id": u.parent_id, "name": u.name, "purpose": u.purpose, "manager_id": u.manager_id,
                "template": u.template, "position": u.position, "member_ids": list(u.members),
                "report_ids": sorted(policy.unit_reports(org, u)) if u.manager_id is not None else [],
            } for u in org.units.values()],
            "rules": [{
                "id": row["id"], "effect": row["effect"], "from": {"kind": row["from_kind"], "id": row["from_id"]},
                "to": {"kind": row["to_kind"], "id": row["to_id"]},
                "kinds": list(readable[row["id"]].kinds) if row["id"] in readable else [],
                "all_kinds": row["kinds"] == ALL_KINDS, "created_at": row["created_at"],
                "readable": row["id"] in readable,
            } for row in _rule_rows(db)],
            "confirmations": {
                "open": [self._open_confirmation(org, pair) for pair in rules.waiting()],
                "given": [{"program_ids": list(pair), "names": [org.programs[p].name for p in pair if p in org.programs],
                           "confirmed_at": at, "valid": self._is_confirmed(org, pair)}
                          for pair, (_, at) in sorted(org.confirmed.items()) if at],
            },
            "limits": self._limits(), "usage": {
                "units": len(org.units), "max_units": MAX_UNITS, "max_levels": MAX_LEVELS,
                "rules": sum(1 for row in _rule_rows(db) if row["kinds"] != ALL_KINDS), "max_rules": MAX_RULES},
        }

    def _limits(self) -> dict:
        changed = stored_limits(self.ctx.db) or {}
        return {name: {"value": changed.get(name, default), "default": default, "min": low, "max": high}
                for name, (default, low, high) in LIMITS.items()}

    def _open_confirmation(self, org: Org, pair: tuple[int, int]) -> dict:
        one, two = org.programs[pair[0]], org.programs[pair[1]]
        return {"type": "reach", "program_ids": list(pair), "names": [one.name, two.name],
                "differs": policy.differences(one.reach, two.reach), "fingerprint": policy.fingerprint(one, two),
                "lapsed": self._is_lapsed(org, pair)}

    def links(self) -> dict:
        """GET /api/teams/links: everything that is open, as if messaging were on."""
        org = load(self.ctx.db)
        return {"enabled": org.enabled, "problem": " ".join(org.problems[:5]) or None,
                "links": _link_list(Policy(org).links())}

    def check(self, sender: int, receiver: int) -> dict:
        """GET /api/teams/links?from=&to=: one answer for each kind, with the reason."""
        org = load(self.ctx.db)
        if sender not in org.programs or receiver not in org.programs:
            raise ApiError(404, "No such program")
        rules = Policy(org)
        answers = []
        for kind in policy.KINDS:
            answer = rules.decide(sender, receiver, kind, (), preview=True)
            answers.append({"kind": kind, "ok": answer.ok, "reason": answer.reason, "text": answer.text,
                            "rule_id": answer.rule_id, "unit_id": answer.unit_id})
        return {"from": sender, "to": receiver, "enabled": org.enabled, "answers": answers}

    # -- writing ----------------------------------------------------------------------------------
    def _check_revision(self, data: dict) -> None:
        value = data.get("revision")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApiError(400, "revision is required: the one this change is based on")
        if value != revision(self.ctx.db):
            raise ApiError(409, "The organisation has changed meanwhile. Load it again and check your change.",
                           code="stale_revision")

    def _ask(self, org: Org, rules: Policy, new: Iterable[tuple[int, int]]) -> None:
        """Note the pairs that wait because of a change the user just made, and forget the notes of
        pairs that no longer wait: if a setting closes one of those later, the user must hear of it."""
        db, waiting = self.ctx.db, set(rules.waiting())
        for pair in new:
            db.x("INSERT OR REPLACE INTO team_reach(low_id, high_id, fingerprint, confirmed_at) VALUES(?,?,?,NULL)",
                 (*pair, self._fingerprint(org, pair)))
        if org.problems:
            return                          # not everything can be read, so "no longer waits" is not certain
        for pair, (_, at) in org.confirmed.items():
            if not at and pair not in waiting:
                db.x("DELETE FROM team_reach WHERE low_id=? AND high_id=? AND COALESCE(confirmed_at, '') = ''", pair)

    def change(self, data: dict) -> dict:
        """POST /api/teams/changes: all changes or none. A preview does the same work and then undoes
        it, so it cannot show anything else than what saving does."""
        changes = data.get("changes")
        if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_CHANGES:
            raise ApiError(400, f"changes must be a list of 1 to {MAX_CHANGES} changes")
        dry_run = as_bool(data, "dry_run")
        db = self.ctx.db
        batch = _Batch(db)
        out: dict = {}
        try:
            with db.tx():
                # A cut must never fail because somebody else changed something meanwhile.
                if not all(isinstance(c, dict) and c.get("op") == "cut" for c in changes):
                    self._check_revision(data)
                before = Policy(load(db))
                for change in changes:
                    batch.apply(change)
                org = load(db)
                if batch.structure:
                    _check_structure(org)
                after = Policy(org)
                new = sorted(set(after.waiting()) - set(before.waiting()))
                self._ask(org, after, new)
                if batch.done:
                    _raise_revision(db)
                org = load(db)              # with the notes of _ask, which "lapsed" depends on
                gained, lost = _compare(before.links(), after.links())
                out = {"revision": revision(db), "dry_run": dry_run, "changed": bool(batch.done), "enabled": org.enabled,
                       "problem": " ".join(org.problems[:5]) or None,
                       "created": {"unit_ids": [], "rule_ids": []} if dry_run else batch.created,
                       "links": {"gained": gained, "lost": lost},
                       "waiting": [self._open_confirmation(org, pair) for pair in new]}
                if dry_run:
                    raise _Preview
        except _Preview:
            out["revision"] = revision(db)
            return out
        for action, detail in batch.done:
            self.ctx.audit.log("user", action, detail)
        self.refresh()
        return out

    def confirm(self, data: dict) -> dict:
        """POST /api/teams/reach: confirm pairs, each with the fingerprint that was shown. All or none."""
        pairs = data.get("pairs")
        if not isinstance(pairs, list) or not 1 <= len(pairs) <= MAX_PAIRS or not all(isinstance(p, dict) for p in pairs):
            raise ApiError(400, 'pairs must be a list of {"program_ids": [id, id], "fingerprint": text}')
        db = self.ctx.db
        done: dict[tuple[int, int], None] = {}              # in the order of the request, each pair once
        with db.tx():
            org = load(db)
            before = Policy(org)
            waiting = set(before.waiting())
            for item in pairs:
                pair = _pair_of(item)
                if pair[0] not in org.programs or pair[1] not in org.programs:
                    raise ApiError(404, "No such program")
                shown = item.get("fingerprint")
                if not isinstance(shown, str):
                    raise ApiError(400, "fingerprint is required: the one that was shown")
                names = "%s and %s" % tuple(org.programs[p].name for p in pair)
                if shown != self._fingerprint(org, pair):
                    raise ApiError(409, f"The access of {names} has changed meanwhile. Look at it again before you "
                                        "confirm it.", code="reach_changed")
                if pair in done:
                    continue
                if pair in waiting:
                    db.x("INSERT OR REPLACE INTO team_reach(low_id, high_id, fingerprint, confirmed_at) VALUES(?,?,?,?)",
                         (*pair, shown, serialize.now_iso()))
                    done[pair] = None
                elif not self._is_confirmed(org, pair):     # confirmed already, from another tab: nothing to do
                    raise ApiError(409, f"{names} no longer need a confirmation.", code="reach_changed")
            after = Policy(load(db))
            gained, _ = _compare(before.links(), after.links())
        for pair in done:
            self.ctx.audit.log("user", "team.reach_confirmed", {
                "program_ids": list(pair), "slugs": [org.programs[p].slug for p in pair],
                "differs": [d["what"] for d in policy.differences(*(org.programs[p].reach for p in pair))]})
        self.refresh()
        return {"revision": revision(db), "confirmed": [list(pair) for pair in done], "links": {"gained": gained}}

    def settings(self, data: dict) -> dict:
        """PUT /api/teams/settings. Switching off always works; switching on needs the page that is
        not there yet."""
        db = self.ctx.db
        dry_run = as_bool(data, "dry_run")
        as_bool(data, "accept_open_routes")             # belongs to switching on; only its type is checked
        on = as_bool(data, "enabled") if data.get("enabled") is not None else None
        limits = data.get("limits")
        if on is None and limits is None:
            raise ApiError(400, "Nothing to change: send enabled or limits")
        if on and not UI_AVAILABLE:
            raise ApiError(409, "Messages between programs cannot be switched on in this version: there is no page yet "
                                "to see and stop them.", code="not_available")
        detail: dict = {}
        try:
            with db.tx():
                if on or limits is not None:
                    self._check_revision(data)
                if on is not None and (db.get_setting(KEY_ENABLED) == "1") != on:
                    db.set_setting(KEY_ENABLED, "1" if on else None)
                    detail["enabled"] = on
                if limits is not None:
                    stored = stored_limits(db)
                    wanted = self._clean_limits(limits, stored or {})
                    if wanted != stored:
                        db.set_setting(KEY_LIMITS, serialize.dumps(wanted) if wanted else None)
                        detail["limits"] = {name: wanted.get(name, LIMITS[name][0]) for name in limits}
                if detail:
                    _raise_revision(db)
                out = {"revision": revision(db), "dry_run": dry_run, "changed": bool(detail), "enabled": enabled(db),
                       "available": UI_AVAILABLE, "limits": self._limits()}
                if dry_run:
                    raise _Preview
        except _Preview:
            out["revision"] = revision(db)
            return out
        if detail:
            self.ctx.audit.log("user", "team.settings", detail)
        self.refresh()
        return out

    @staticmethod
    def _clean_limits(raw: Any, stored: dict[str, int]) -> dict[str, int]:
        """The changed limits after this request. null puts one back to its default."""
        if not isinstance(raw, dict):
            raise ApiError(400, "limits must be an object of limit names to numbers")
        out = dict(stored)
        for name, value in raw.items():
            if name not in LIMITS:
                raise ApiError(400, "limits can only have: " + ", ".join(LIMITS))
            default, low, high = LIMITS[name]
            number = as_int(raw, name, default, low, high)
            out.pop(name, None)
            if value is not None and number != default:
                out[name] = number
        return {name: out[name] for name in LIMITS if name in out}

    # -- changes elsewhere --------------------------------------------------------------------------
    def refresh(self) -> None:
        """Something changed that links depend on: a program, a provider, an MCP server, the
        organisation. Tells open pages if what they show has changed. Never raises: the change itself
        is already saved."""
        try:
            db = self.ctx.db
            # This looks at every program, so that ``program_seen`` need not do it again for each of
            # the others that the same change is about.
            self._access = {row["id"]: self._access_of(serialize.program_static(row))
                            for row in db.q("SELECT * FROM programs")}
            if db.one("SELECT 1 AS n FROM team_reach WHERE COALESCE(confirmed_at, '') = '' LIMIT 1"):
                with db.tx():
                    org = load(db)
                    self._ask(org, Policy(org), ())
            mark, needs_you = self._current()
            known, self._mark = self._mark, mark
            if known is not None and mark != known:
                self.ctx.events.publish("teams.updated", {"revision": mark[0], "enabled": mark[1], "needs_you": needs_you})
        except Exception:
            log.exception("could not work out what changed for the teams")

    @staticmethod
    def _access_of(program: dict) -> list:
        return [program[key] for key in ("allow_internet", "allow_sudo", "local_network", "approval_mode", "allowed_tools",
                                         "provider_id")]

    def program_seen(self, program: dict) -> None:
        """Called with every published Program. Most of those are about status; only a change of what
        the program may do or which provider it uses matters here."""
        if self._access.get(program["id"]) != self._access_of(program):
            self.refresh()


def refresh(ctx) -> None:
    """For code that deletes programs or changes providers or MCP servers (see ``TeamService.refresh``)."""
    service = getattr(ctx, "teams", None)
    if service is not None:
        service.refresh()


def _link_list(links: dict[tuple[int, int], tuple[str, ...]]) -> list[dict]:
    return [{"from": sender, "to": receiver, "kinds": list(kinds)} for (sender, receiver), kinds in sorted(links.items())]


def _compare(before: dict, after: dict) -> tuple[list[dict], list[dict]]:
    """(links gained, links lost), each with the kinds that were not there on the other side."""
    def missing(one: dict, other: dict) -> dict:
        out = {key: tuple(k for k in kinds if k not in other.get(key, ())) for key, kinds in one.items()}
        return {key: kinds for key, kinds in out.items() if kinds}
    return _link_list(missing(after, before)), _link_list(missing(before, after))
