"""The organisation of the programs: units, members, managers, rules, confirmations (SPEC Deviations
"Program teams"). ``team_policy.py`` decides who may send what to whom; this module reads and writes
what it decides on.

* Only the user changes any of it, through ``/api/teams`` (api_teams.py). The messages themselves are in
  team_messages.py. ``UI_AVAILABLE`` says that there is a page that shows them.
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

from . import audience, secret_requests, serialize
from . import team_policy as policy
from .api_util import ApiError, as_bool, as_int, as_str
from .team_policy import ALLOW, DENY, PROGRAM, UNIT, Org, Policy, Program, Reach, Rule, Unit

log = logging.getLogger("cybertron.teams")

# Is there a page where the user can see and stop messages (Teams)? Without one they cannot be switched on,
# whatever the database says. They are off all the same until the user switches them on there.
UI_AVAILABLE = True

MAX_UNITS = 64
MAX_LEVELS = 5
MAX_RULES = 500             # without the rules that forbid everything: a cut must always be possible
MAX_CHANGES = 200
MAX_PROGRAMS = 64           # as in programs.py, which imports this module
MAX_PAIRS = MAX_PROGRAMS * (MAX_PROGRAMS - 1) // 2
STARTER_UNITS = ("R&D", "Marketing", "Accounting", "Coding", "Sales", "Support", "Feature requests")
ALL_KINDS = "*"             # how team_rules.kinds says "everything, also kinds added later"
MAX_PASSES = 2000           # given ones; a pass is for one pair and one program in between

KEY_ENABLED, KEY_REVISION, KEY_LIMITS = "team_enabled", "team_revision", "team_limits"
# Limits for messages: name -> (default, lowest, highest).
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
    "work_minutes_per_run": (120, 5, 1440),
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
PASS_GIVE = "pass.give"
# How programs can still reach each other, and work on, whatever the rules for messages say. Shown before messages
# are switched on, and the user has to accept them. Empty once these ways are closed (design: piece (e)).
OPEN_ROUTES = (
    {"id": "ports", "title": "Ports on this machine",
     "text": "A program can connect to a server that another program has started on the grid machine, also with internet switched off."},
    {"id": "shared_memory", "title": "Shared temporary places",
     "text": "Programs can leave files for each other in /var/tmp and /dev/shm, and can use sockets that have no file."},
    {"id": "background_jobs", "title": "Background jobs after Kill",
     "text": "Kill stops every run and all messages, but not commands that a program has started in the background. They go on until they "
             "end or the desktop is stopped."},
)
# "Always allow" for these does not turn an asking program into one that acts on its own. Calling off a task
# it has sent itself is not acting with what it can get at.
_TALKING_TOOLS = frozenset({"team_send", "team_reply", "team_cancel"})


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
    if secret_requests.is_grant(tool):
        return True
    return (tool.startswith(MCP_PREFIX) or tool in APPROVAL_SERVER_TOOLS
            or (TOOL_CLASS.get(tool) in ("write", "screen") and tool not in APPROVAL_EXEMPT))


def _approval(row: dict) -> str:
    if row.get("outside_cards"):
        return "ask"            # all it may always do is open pages: whatever else leaves asks (outside.py)
    mode = str(row.get("approval_mode") or "auto")
    if mode == "ask" and any(isinstance(t, str) and acts(t) for t in serialize.loads(row.get("allowed_tools"), [])):
        return "auto"
    return mode


def _programs(db) -> dict[int, Program]:
    """Every program with its reach."""
    rows = db.q("SELECT id, slug, name, created_at, provider_id, model, approval_mode, outside_cards, allowed_tools, "
                "allow_sudo, allow_internet, local_network FROM programs ORDER BY id")
    providers = db.q("SELECT id, protocol, base_url, model, is_default FROM providers ORDER BY id")
    by_id = {p["id"]: p for p in providers}
    # The same choice as Runtime._provider_for: its own, else the default, else the first.
    fallback = next((p for p in providers if p["is_default"] == 1), providers[0] if providers else None)
    servers, commands, secrets = [], [], []             # each: (resource id, its program or 0, what it gives)
    for row in db.q("SELECT id, program_id, name, kind, env, mcp FROM resources ORDER BY id"):
        rid, owner, name = row["id"], row["program_id"], str(row["name"] or "")
        variables = {*map(str, serialize.loads(row["env"], {}))}       # in the program's env file, whatever it belongs to
        cfg = serialize.loads(row["mcp"], {}) if row["kind"] == "mcp" else {}
        if row["kind"] == "mcp" and cfg.get("enabled") is not False:
            # HTTP servers are contacted by the control server, so they work with internet off. A command
            # server runs as the program itself and reaches what the program reaches, but it can be a tool
            # the other one lacks. Like mcp.py: everything that is not a command server is an HTTP server.
            # A tool of it that the user has switched off is one that the other program may have.
            stdio, off = cfg.get("transport") == "stdio", cfg.get("disabled_tools")
            off = sorted(map(str, off)) if isinstance(off, list) else []
            more = cfg.get("env" if stdio else "headers")
            variables |= {*map(str, more)} if isinstance(more, dict) else set()
            if stdio:
                commands.append((rid, owner, (rid, name, policy.digest([cfg.get("command"), cfg.get("args"), *([off] if off else [])]))))
            else:
                servers.append((rid, owner, str(cfg.get("url") or "") + (" without " + ", ".join(off) if off else "")))
        if variables:
            secrets.append((rid, owner, (rid, name, tuple(sorted(variables)))))
    rules = audience.restricted(db, audience.RESOURCE)

    def of(program_id: int, entries: list[tuple]) -> tuple:
        return tuple(sorted({what for rid, owner, what in entries
                             if owner == program_id or (not owner and audience.visible(rules, rid, program_id))}))
    out = {}
    for row in rows:
        provider = by_id.get(row["provider_id"]) or fallback
        out[row["id"]] = Program(
            id=row["id"], slug=row["slug"] or "", name=row["name"] or row["slug"] or "", created_at=row["created_at"],
            model=row["model"] or (provider["model"] if provider else "") or "",
            reach=Reach(
                internet=bool(row["allow_internet"]), sudo=bool(row["allow_sudo"]),
                local_network=tuple(sorted(set(serialize.local_network(row)))), mcp=of(row["id"], servers),
                approval=_approval(row),
                provider=(provider["protocol"] or "openai", provider["base_url"] or "") if provider else ("", ""),
                tools=of(row["id"], commands), credentials=of(row["id"], secrets)))
    return out


def _units(db, programs: dict[int, Program], problems: list[str]) -> dict[int, Unit]:
    rows = {r["id"]: r for r in db.q("SELECT id, parent_id, name, purpose, manager_id, template, position, paused "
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
            members=tuple(members[unit_id]), position=row["position"] if isinstance(row["position"], int) else 0,
            paused=bool(row["paused"]))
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


def limits(db) -> dict[str, int]:
    """The limits that apply. When they cannot be read, nothing is sent anyway (``Org.problems``)."""
    changed = stored_limits(db) or {}
    return {name: changed.get(name, default) for name, (default, _, _) in LIMITS.items()}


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
    org.noted = {(row["low_id"], row["high_id"]): str(row["providers"] or "")
                 for row in db.q("SELECT low_id, high_id, providers FROM team_links")}
    for row in db.q("SELECT program_id, origin_id FROM team_exposure"):
        org.exposure.setdefault(row["program_id"], set()).add(row["origin_id"])
    for row in db.q("SELECT low_id, high_id, carrier_id, fingerprint, given_at FROM team_passes"):
        org.passes[(row["low_id"], row["high_id"], row["carrier_id"])] = (str(row["fingerprint"] or ""), str(row["given_at"] or ""))
    return org


# =============================================================================================
# programs that come and go (called inside the transaction that creates or deletes the program)
# =============================================================================================
def _raise_revision(db) -> None:
    db.x("INSERT INTO settings(key, value) VALUES(?, '1') "
         "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1", (KEY_REVISION,))


def add_program(db, program_id: int, slug: str, created_at: str | None) -> None:
    """Note which program this id means: SQLite can give the id of a deleted program out again. Twice,
    because the first version with teams keeps ``team_programs`` correct but knows nothing of messages."""
    for table in ("team_programs", "team_known"):
        db.x(f"INSERT OR REPLACE INTO {table}(program_id, slug, created_at) VALUES(?,?,?)", (program_id, slug, created_at))


def remove_program(db, program_id: int) -> None:
    """Take a program out of everything here. The next program with its id must inherit nothing."""
    _remove_messages(db, program_id)
    db.x("DELETE FROM team_programs WHERE program_id=?", (program_id,))
    db.x("DELETE FROM team_members WHERE program_id=?", (program_id,))
    db.x("UPDATE team_units SET manager_id=NULL WHERE manager_id=?", (program_id,))
    db.x("DELETE FROM team_rules WHERE (from_kind=? AND from_id=?) OR (to_kind=? AND to_id=?)",
         (PROGRAM, program_id, PROGRAM, program_id))
    db.x("DELETE FROM team_reach WHERE low_id=? OR high_id=?", (program_id, program_id))
    _raise_revision(db)


def _remove_messages(db, program_id: int) -> None:
    """What concerns messages: the texts stay in the log under the name the program had, and everything
    that still waits for it or comes from it ends. Plain SQL, because it also runs before the server
    does; ``TeamMessages.settle`` then tells those who waited. Its id stays nowhere."""
    now = serialize.now_iso()
    db.x("UPDATE team_chains SET state='closed', reason='deleted' WHERE program_id=? AND state='open'", (program_id,))
    for states, kinds, final in (("'waiting','opened'", "'question','task'", "cancelled"),
                                 ("'waiting'", "'note','reply','outcome'", "blocked")):
        # Whoever asked the program hears of it. The program itself cannot any more.
        db.x(f"UPDATE team_messages SET state='{final}', reason='deleted', ended_at=?, quiet=MAX(quiet, from_id IS ?) "
             f"WHERE state IN ({states}) AND kind IN ({kinds}) AND (from_id=? OR to_id=?)",
             (now, program_id, program_id, program_id))
    db.x("UPDATE team_runs SET outcome='stopped', ended_at=? WHERE program_id=? AND outcome IS NULL", (now, program_id))
    # What it has put on the user's list: nobody is left to get an answer.
    db.x("UPDATE team_escalations SET state='closed', reason='deleted', ended_at=? WHERE program_id=? AND state IN ('open','answered')",
         (now, program_id))
    for table, column in (("team_messages", "from_id"), ("team_messages", "to_id"), ("team_chains", "program_id"),
                          ("team_runs", "program_id"), ("team_runs", "charged_to"), ("team_escalations", "program_id")):
        db.x(f"UPDATE {table} SET {column}=NULL WHERE {column}=?", (program_id,))
    for row in db.q("SELECT id, via FROM team_messages WHERE via LIKE ?", (f"%{program_id}%",)):
        via = serialize.loads(row["via"], [])
        if program_id in via:
            db.x("UPDATE team_messages SET via=? WHERE id=?", (serialize.dumps([p for p in via if p != program_id]), row["id"]))
    for row in db.q("SELECT id, origins FROM team_escalations WHERE origins LIKE ?", (f"%{program_id}%",)):
        origins = serialize.loads(row["origins"], [])
        kept = [o for o in origins if not (isinstance(o, list) and o and o[0] == program_id)] if isinstance(origins, list) else []
        if kept != origins:
            db.x("UPDATE team_escalations SET origins=? WHERE id=?", (serialize.dumps(kept), row["id"]))
    db.x("DELETE FROM team_exposure WHERE program_id=? OR origin_id=?", (program_id, program_id))
    db.x("DELETE FROM team_passes WHERE low_id=? OR high_id=? OR carrier_id=?", (program_id,) * 3)
    db.x("DELETE FROM team_links WHERE low_id=? OR high_id=?", (program_id, program_id))
    db.x("DELETE FROM team_known WHERE program_id=?", (program_id,))


def covering(db, program_id: int) -> list[str]:
    """The names of the paused units that hold this program."""
    row = next(iter(db.q("SELECT own_paused FROM team_programs WHERE program_id=?", (program_id,))), None)
    if row is None or row["own_paused"] is None:
        return []
    # Only the units: this is asked for every program that a page shows.
    programs = {r["id"]: None for r in db.q("SELECT id FROM programs")}
    return policy.paused_by(Org(programs=programs, units=_units(db, programs, []))).get(program_id, [])


def sync_pauses(db, org: Org) -> dict[int, bool]:
    """Make ``programs.paused``, the one flag all code reads, agree with the paused units. When a unit
    comes to cover a program, the program's own flag is kept in ``own_paused`` and comes back when no
    unit covers it any more. Returns the programs whose flag changed."""
    covered, changed = policy.paused_by(org), {}
    for row in db.q("SELECT p.id, p.paused, t.own_paused FROM programs p JOIN team_programs t ON t.program_id=p.id"):
        paused, own = bool(row["paused"]), row["own_paused"]
        if row["id"] in covered:
            if own is None:
                db.x("UPDATE team_programs SET own_paused=? WHERE program_id=?", (int(paused), row["id"]))
            wanted = True
        elif own is not None:
            db.x("UPDATE team_programs SET own_paused=NULL WHERE program_id=?", (row["id"],))
            wanted = bool(own)
        else:
            continue
        if wanted != paused:
            db.x("UPDATE programs SET paused=? WHERE id=?", (int(wanted), row["id"]))
            changed[row["id"]] = wanted
    return changed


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
    # Against our own note of it: a version that knows units but no messages has corrected the other one.
    known = {r["program_id"]: (r["slug"], r["created_at"]) for r in db.q("SELECT program_id, slug, created_at FROM team_known")}
    used = {r["id"] for r in db.q(
        "SELECT program_id AS id FROM team_exposure UNION SELECT origin_id FROM team_exposure UNION SELECT low_id FROM team_passes "
        "UNION SELECT high_id FROM team_passes UNION SELECT carrier_id FROM team_passes UNION SELECT low_id FROM team_links "
        "UNION SELECT high_id FROM team_links UNION SELECT from_id FROM team_messages UNION SELECT to_id FROM team_messages "
        "UNION SELECT program_id FROM team_chains UNION SELECT program_id FROM team_runs UNION SELECT charged_to FROM team_runs "
        "UNION SELECT program_id FROM team_escalations")} - {None}
    for program_id in (used | set(known)) - {p for p, who in known.items() if programs.get(p) == who}:
        _remove_messages(db, program_id)
        same.discard(program_id)
    # The user's list says itself whose an item is: a version that knows messages but no such items keeps
    # ``team_known`` right, and can have given the id of a deleted program to the next one.
    for row in db.q("SELECT id, program_id, program_created FROM team_escalations WHERE program_id IS NOT NULL"):
        if programs.get(row["program_id"], (None, None))[1] != row["program_created"]:
            db.x("UPDATE team_escalations SET program_id=NULL, reason=CASE WHEN state IN ('open','answered') THEN 'deleted' ELSE reason END, "
                 "ended_at=CASE WHEN state IN ('open','answered') THEN ? ELSE ended_at END, "
                 "state=CASE WHEN state IN ('open','answered') THEN 'closed' ELSE state END WHERE id=?", (serialize.now_iso(), row["id"]))
    for program_id, (slug, created_at) in programs.items():
        if program_id not in same or program_id not in known:
            row = next(iter(db.q("SELECT slug, created_at FROM team_programs WHERE program_id=?", (program_id,))), None)
            if row is not None and (row["slug"], row["created_at"]) == (slug, created_at):
                db.x("INSERT OR REPLACE INTO team_known(program_id, slug, created_at) VALUES(?,?,?)", (program_id, slug, created_at))
            else:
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
            "confirmation.revoke": self.confirmation_revoke, "pass.revoke": self.pass_revoke,
            PASS_GIVE: None,                                # TeamService._give: it needs the policy before and after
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
        programs = _programs(self.db)
        if programs[low].reach == programs[high].reach:
            # It was about a new provider for both. Then the note of it is all that says the user has agreed.
            self.db.x("DELETE FROM team_links WHERE low_id=? AND high_id=?", (low, high))
        self._note("confirmation.revoke", {"program_ids": [low, high], "slugs": slugs})

    def pass_revoke(self, data: dict) -> None:
        low, high = _pair_of(data)
        carrier = self._program(_need_id(data, "carrier_id"))
        slugs = [self._program(low)["slug"], self._program(high)["slug"]]
        if not self.db.x("UPDATE team_passes SET given_at=NULL WHERE low_id=? AND high_id=? AND carrier_id=? "
                         "AND COALESCE(given_at, '') != ''", (low, high, carrier["id"])):
            raise ApiError(404, "There is no pass for these programs")
        self._note("pass.revoke", {"carrier": carrier["slug"], "program_ids": [low, high], "slugs": slugs}, action="team.pass")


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
        self._access: dict[int, list] = {}          # per program: what links depend on, as of the last refresh
        self._mark: tuple | None = None             # what open pages know; None: nothing yet
        self.refresh()                              # also tidies up after an older version, like ``reconcile``

    # -- reading ----------------------------------------------------------------------------------
    def _current(self) -> tuple[tuple, int]:
        """(everything GET /api/teams shows that can change without a request to it, needs_you).
        Cheap while nothing is set up, because every program update comes through here."""
        db = self.ctx.db
        if not db.one("SELECT 1 AS n WHERE EXISTS(SELECT 1 FROM team_units) OR EXISTS(SELECT 1 FROM team_members) "
                      "OR EXISTS(SELECT 1 FROM team_rules) OR EXISTS(SELECT 1 FROM team_reach) OR EXISTS(SELECT 1 FROM team_messages) "
                      "OR EXISTS(SELECT 1 FROM team_escalations WHERE state IN ('open','answered')) "
                      "OR EXISTS(SELECT 1 FROM team_programs WHERE hold IS NOT NULL)") and stored_limits(db) is not None:
            return (revision(db), enabled(db), 0), 0
        org = load(db)
        rules = Policy(org)
        waiting = [(pair, self._is_lapsed(org, pair), self._fingerprint(org, pair)) for pair in rules.waiting()]
        given = [(pair, self._is_confirmed(org, pair)) for pair, (_, at) in sorted(org.confirmed.items()) if at]
        passes = [(key, at, rules.has_pass(key[2], *key[:2])) for key, (_, at) in sorted(org.passes.items())]
        held = [(h["program_id"], h["reason"]) for h in self._held()]
        reached = self._messages.activity()["reached"] if self._messages is not None else []
        unclear = self._unclear(rules)
        missing = self._messages.missing_passes(rules) if self._messages is not None else ()
        problems = self._problems(org)
        # What programs have put on the user's list: an open item waits for the user, an answered one for its program.
        asked = [(row["id"], row["state"]) for row in db.q(
            "SELECT id, state FROM team_escalations WHERE state IN ('open','answered') ORDER BY id")]
        needs_you = (sum(1 for _, lapsed, _ in waiting if lapsed) + bool(problems) + len(held) + len(reached)
                     + len(unclear) + len(missing) + sum(1 for _, state in asked if state == "open"))
        return (revision(db), org.enabled, needs_you, waiting, given, problems, passes, held, reached, unclear, asked), needs_you

    def _problems(self, org: Org) -> str | None:
        """Why nothing is delivered at all, in words for the user."""
        found = org.problems[:5]
        if self._messages is not None and not self._messages.in_order:
            found = [*found, "The messages between programs could not be put in order, so none are sent or delivered. "
                             "The server tries it again every 30 seconds; its log says what is wrong."]
        return " ".join(found) or None

    @property
    def _messages(self):
        """The messages themselves (team_messages.py); None in a test that has no need for them."""
        return getattr(self.ctx, "team_messages", None)

    def _held(self) -> list[dict]:
        return self.ctx.db.q("SELECT t.program_id, t.hold AS reason FROM team_programs t JOIN programs p ON p.id=t.program_id "
                             "WHERE t.hold IS NOT NULL ORDER BY t.program_id")

    def _unclear(self, rules: Policy) -> list[dict]:
        """Programs of which nobody knows what they can get at, because a change to it has failed. Nothing is
        delivered to or from them, so the user has to hear of it. Only those that have a link."""
        programs = getattr(self.ctx, "programs", None)
        unclear = programs.unclear_access() if programs is not None else {}
        linked = {p for pair in rules.linked_pairs() for p in pair} if unclear else set()
        return [{"program_id": p, "what": what} for p, what in sorted(unclear.items()) if p in linked]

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
        stopped = rules.stopped()
        return {
            "revision": revision(db), "enabled": org.enabled, "available": UI_AVAILABLE,
            "problem": self._problems(org), "needs_you": self._current()[1],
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
                "open": [*self._open_confirmations(rules, rules.waiting(), stopped), *self._open_passes(rules, stopped)],
                "given": [*({"type": "reach", "program_ids": list(pair), "names": [org.programs[p].name for p in pair if p in org.programs],
                             "confirmed_at": at, "valid": self._is_confirmed(org, pair)}
                            for pair, (_, at) in sorted(org.confirmed.items()) if at),
                          *({"type": "pass", "program_ids": list(key[:2]), "carrier_id": key[2],
                             "names": [org.programs[p].name for p in key[:2] if p in org.programs],
                             "carrier_name": org.programs[key[2]].name if key[2] in org.programs else "",
                             "confirmed_at": at, "valid": rules.has_pass(key[2], *key[:2])}
                            for key, (_, at) in sorted(org.passes.items()) if at)],
            },
            "paused_unit_ids": [u.id for u in org.units.values() if u.paused], "held": self._held(), "unclear": self._unclear(rules),
            "exposure": [{"program_id": p, "origin_ids": sorted(origins)} for p, origins in sorted(org.exposure.items())],
            "activity": self._messages.activity() if self._messages is not None else None,
            "escalations": self._messages.escalations(org) if self._messages is not None else [],
            "limits": self._limits(), "usage": {
                "units": len(org.units), "max_units": MAX_UNITS, "max_levels": MAX_LEVELS,
                "rules": sum(1 for row in _rule_rows(db) if row["kinds"] != ALL_KINDS), "max_rules": MAX_RULES},
        }

    def _limits(self) -> dict:
        changed = stored_limits(self.ctx.db) or {}
        return {name: {"value": changed.get(name, default), "default": default, "min": low, "max": high}
                for name, (default, low, high) in LIMITS.items()}

    def _open_confirmations(self, rules: Policy, pairs: list[tuple[int, int]], stopped: list[policy.Stopped]) -> list[dict]:
        """``stopped``: ``rules.stopped()``. Looked through once for all pairs, because with many programs
        there can be thousands of both."""
        between: dict[tuple[int, int], list[policy.Stopped]] = {}
        for s in stopped if pairs else ():
            between.setdefault(policy.pair(s.carrier, s.receiver), []).append(s)
        return [self._open_confirmation(rules, pair, between.get(pair, [])) for pair in pairs]

    def _open_confirmation(self, rules: Policy, pair: tuple[int, int], stopped: list[policy.Stopped]) -> dict:
        """``stopped``: what one of the two cannot pass on to the other one."""
        org = rules.org
        one, two = org.programs[pair[0]], org.programs[pair[1]]
        # Once the two may write to each other, each of them has text of the other one, and of everybody whom that
        # one has read, and then there may be somebody it can no longer write to. So the user is asked about that
        # now, too.
        ahead = rules.stopped({reader: ({writer} | org.exposure.get(writer, set())) - org.exposure.get(reader, set()) - {reader}
                               for reader, writer in (pair, pair[::-1]) if reader in rules.writes(writer)})
        return {"type": "reach", "program_ids": list(pair), "names": [one.name, two.name], "models": [one.model, two.model],
                "differs": policy.differences(one.reach, two.reach), "fingerprint": policy.fingerprint(one, two),
                "provider_changed": self._provider_changes(rules, pair), "lapsed": self._is_lapsed(org, pair),
                "passes_needed": self._passes_needed(rules, [*stopped, *ahead])}

    @staticmethod
    def _provider_changes(rules: Policy, pair: tuple[int, int]) -> list[dict]:
        """Whose provider is another one than when the user allowed this link. ``from`` is null when
        nobody noted it, because a version without these notes made the link."""
        if not rules.provider_changed(*pair):
            return []
        was = serialize.loads((rules.org.noted or {}).get(pair), [])
        out = []
        for n, program_id in enumerate(pair):
            now = rules.org.programs[program_id].reach.provider
            old = was[n] if len(was) == 2 and isinstance(was[n], list) and len(was[n]) == 2 else None
            if old is None or tuple(old) != now:
                out.append({"program_id": program_id, "from": policy.provider_dict(old) if old else None, "to": policy.provider_dict(now)})
        return out

    def _passes_needed(self, rules: Policy, stopped: Iterable[policy.Stopped], shown: Policy | None = None) -> list[dict]:
        """The passes that would let text through which is stopped. ``shown``: the policy whose fingerprint
        goes with them; in a preview the one from before the change, which a save then compares."""
        org, found = rules.org, {}
        for s in stopped:
            key = (*policy.pair(s.origin, s.receiver), s.carrier)
            entry = found.setdefault(key, {
                "type": "pass", "program_ids": list(key[:2]), "names": [org.programs[p].name for p in key[:2]],
                "carrier_id": s.carrier, "carrier_name": org.programs[s.carrier].name, "reason": s.reason,
                "fingerprint": (shown or rules).pass_fingerprint(*key[:2])})
            if s.reason == "denied":
                entry["reason"] = "denied"
        return [found[key] for key in sorted(found)]

    def _open_passes(self, rules: Policy, stopped: list[policy.Stopped]) -> list[dict]:
        """Passes that somebody waited for, or that ended, and that would still let something through.
        "blocks": a message that was sent already waits for it; only those count in needs_you."""
        missing = self._messages.missing_passes(rules) if self._messages is not None else ()
        return [{**entry, "lapsed": bool(rules.org.passes[key][1]), "blocks": key in missing} for entry in self._passes_needed(rules, stopped)
                for key in ((*entry["program_ids"], entry["carrier_id"]),) if key in rules.org.passes]

    def links(self) -> dict:
        """GET /api/teams/links: everything that is open, as if messaging were on."""
        org = load(self.ctx.db)
        return {"enabled": org.enabled, "problem": self._problems(org),
                "links": [{**link, "from_model": org.programs[link["from"]].model, "to_model": org.programs[link["to"]].model}
                          for link in _link_list(Policy(org).links())]}

    def check(self, sender: int, receiver: int) -> dict:
        """GET /api/teams/links?from=&to=: one answer for each kind, with the reason; what a send would get now."""
        org = load(self.ctx.db)
        if sender not in org.programs or receiver not in org.programs:
            raise ApiError(404, "No such program")
        rules = Policy(org)
        answers = []
        for kind in policy.KINDS:
            answer = rules.decide(sender, receiver, kind, org.exposure.get(sender, ()), preview=True)
            answers.append({"kind": kind, "ok": answer.ok, "reason": answer.reason, "text": answer.text,
                            "rule_id": answer.rule_id, "unit_id": answer.unit_id, "origin_id": answer.origin_id})
        return {"from": sender, "to": receiver, "enabled": org.enabled, "answers": answers,
                "from_model": org.programs[sender].model, "to_model": org.programs[receiver].model}

    # -- writing ----------------------------------------------------------------------------------
    def _saving(self):
        """One transaction. With the messages around it, so that what a change does to them is part of it,
        and is undone with it in a preview."""
        return self._messages.change() if self._messages is not None else self.ctx.db.tx()

    def _check_revision(self, data: dict) -> None:
        value = data.get("revision")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApiError(400, "revision is required: the one this change is based on")
        if value != revision(self.ctx.db):
            raise ApiError(409, "The organisation has changed meanwhile. Load it again and check your change.",
                           code="stale_revision")

    def _note_links(self, org: Org, before: Policy) -> Policy:
        """Note the providers for the links the user has just made: a link is for the providers of that
        moment. Returns the policy with these notes."""
        db, linked, was = self.ctx.db, Policy(org).linked_pairs(), before.linked_pairs()
        for pair in linked - was:
            org.noted[pair] = policy.providers(*(org.programs[p] for p in pair))
            db.x("INSERT OR REPLACE INTO team_links(low_id, high_id, providers, noted_at) VALUES(?,?,?,?)",
                 (*pair, org.noted[pair], serialize.now_iso()))
        if not org.problems:                # otherwise it is not certain that they are gone
            for pair in was - linked:
                org.noted.pop(pair, None)
                db.x("DELETE FROM team_links WHERE low_id=? AND high_id=?", pair)
        return Policy(org)

    def _give(self, before: Policy, after: Policy, item: dict) -> dict | None:
        """Give a pass: this program may send text of the one to the other, in both directions. The
        fingerprint is the one from before the change it comes with. None: it is there already."""
        low, high = _pair_of(item)
        carrier, shown = _need_id(item, "carrier_id"), item.get("fingerprint")
        if not isinstance(shown, str):
            raise ApiError(400, "fingerprint is required: the one that was shown")
        org = after.org
        if any(p not in org.programs or p not in before.org.programs for p in (low, high, carrier)):
            raise ApiError(404, "No such program")
        names = "%s and %s" % (org.programs[low].name, org.programs[high].name)
        if shown != before.pass_fingerprint(low, high):
            raise ApiError(409, f"The access of {names}, or a rule between them, has changed meanwhile. Look at it again "
                                "before you give a pass.", code="reach_changed")
        if after.has_pass(carrier, low, high):
            return None
        if not after.may_need_pass(carrier, low, high):
            if before.may_need_pass(carrier, low, high):
                return None                 # until this request, which has also confirmed the two
            raise ApiError(409, f"{org.programs[carrier].name} needs no pass for {names}.", code="reach_changed")
        db = self.ctx.db
        if db.one("SELECT COUNT(*) AS n FROM team_passes WHERE given_at IS NOT NULL")["n"] >= MAX_PASSES:
            raise ApiError(409, f"There can be at most {MAX_PASSES} passes", code="limit_reached")
        fingerprint, now = after.pass_fingerprint(low, high), serialize.now_iso()
        db.x("INSERT OR REPLACE INTO team_passes(low_id, high_id, carrier_id, fingerprint, given_at) VALUES(?,?,?,?,?)",
             (low, high, carrier, fingerprint, now))
        org.passes[(low, high, carrier)] = (fingerprint, now)
        return {"op": PASS_GIVE, "carrier": org.programs[carrier].slug, "program_ids": [low, high],
                "slugs": [org.programs[low].slug, org.programs[high].slug]}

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
        db, messages = self.ctx.db, self._messages
        batch = _Batch(db)
        passes = [c for c in changes if isinstance(c, dict) and c.get("op") == PASS_GIVE]
        rest = [c for c in changes if not (isinstance(c, dict) and c.get("op") == PASS_GIVE)]
        # A cut must never fail because somebody else changed something meanwhile. Passes that come with
        # it are only given on what the user has seen: otherwise they are left out, and the answer says so.
        only_cuts = bool(rest) and all(isinstance(c, dict) and c.get("op") == "cut" for c in rest)
        shown = data.get("revision")
        left_out = only_cuts and bool(passes) and (isinstance(shown, bool) or shown != revision(db))
        out: dict = {}
        flags: dict[int, bool] = {}
        try:
            with self._saving():
                if not only_cuts:
                    self._check_revision(data)
                before = Policy(load(db))
                for change in rest:
                    batch.apply(change)
                org = load(db)
                if batch.structure:
                    _check_structure(org)
                    flags = sync_pauses(db, org)
                after = self._note_links(org, before)
                new = sorted(set(after.waiting()) - set(before.waiting()))
                self._ask(org, after, new)
                for item in passes if not left_out else ():
                    try:
                        given = self._give(before, after, item)
                    except ApiError as exc:
                        if not only_cuts or exc.status == 400:
                            raise
                        left_out = True
                        continue
                    if given is not None:
                        batch.done.append(("team.pass", given))
                if batch.done:
                    _raise_revision(db)
                org = load(db)              # with the notes of _ask, which "lapsed" depends on
                rules = Policy(org)
                effect = messages.recheck(rules) if messages is not None and batch.done else {"ending": [], "blocked": []}
                gained, lost = _compare(before.links(), after.links())
                known, stopped = {(s.carrier, s.origin, s.receiver) for s in before.stopped()}, rules.stopped()
                out = {"revision": revision(db), "dry_run": dry_run, "changed": bool(batch.done), "enabled": org.enabled,
                       "problem": self._problems(org),
                       "created": {"unit_ids": [], "rule_ids": []} if dry_run else batch.created,
                       "links": {"gained": gained, "lost": lost},
                       "waiting": self._open_confirmations(rules, new, stopped),
                       "requests_ending": effect["ending"], "messages_blocked": effect["blocked"],
                       "pausing": sorted(p for p, paused in flags.items() if paused),
                       "resuming": sorted(p for p, paused in flags.items() if not paused),
                       "passes_needed": self._passes_needed(
                           rules, [s for s in stopped if (s.carrier, s.origin, s.receiver) not in known], shown=before if dry_run else None),
                       "passes_left_out": left_out}
                if dry_run:
                    raise _Preview
        except _Preview:
            out["revision"] = revision(db)
            return out
        for action, detail in batch.done:
            self.ctx.audit.log("user", action, detail)
        self._apply_pauses(flags)
        self.refresh()
        return out

    def _apply_pauses(self, flags: dict[int, bool]) -> None:
        """The flags are saved; now the runs must notice, all at once."""
        if flags:
            self.ctx.runtime.pauses_changed(flags)
            for program_id in flags:
                self.ctx.programs.publish(program_id)

    def pause_unit(self, unit_id: int, paused: bool) -> dict:
        """POST /api/teams/units/{id}/pause and /resume: the unit, its manager and everything below it."""
        db = self.ctx.db
        with db.tx():
            row = db.one("SELECT id, name, paused FROM team_units WHERE id=?", (unit_id,))
            if row is None:
                raise ApiError(404, "No such unit")
            changed = bool(row["paused"]) != paused
            db.x("UPDATE team_units SET paused=? WHERE id=?", (int(paused), unit_id))
            if changed:
                _raise_revision(db)
            org = load(db)
            flags = sync_pauses(db, org)
            covered = sorted(policy.paused_by(org))
        if changed:
            self.ctx.audit.log("user", "team.pause" if paused else "team.resume", {
                "unit_id": unit_id, "unit": row["name"], "slugs": [org.programs[p].slug for p in flags if p in org.programs]})
        self._apply_pauses(flags)
        # Also those whose own flag did not change: what they say about why they are paused did.
        for program_id in org.programs:
            if changed and program_id not in flags:
                self.ctx.programs.publish(program_id)
        self.refresh()
        if self._messages is not None:
            self._messages.poke()
        return {"revision": revision(db), "changed": changed, "paused_program_ids": covered}

    def confirm(self, data: dict) -> dict:
        """POST /api/teams/reach: confirm pairs, each with the fingerprint that was shown. All or none."""
        passes = data.get("passes") or []
        pairs = data.get("pairs") if data.get("pairs") is not None or not passes else []
        if (not isinstance(pairs, list) or not 1 <= len(pairs) + bool(passes) or len(pairs) > MAX_PAIRS
                or not all(isinstance(p, dict) for p in pairs)):
            raise ApiError(400, 'pairs must be a list of {"program_ids": [id, id], "fingerprint": text}')
        if not isinstance(passes, list) or len(passes) > MAX_PASSES or not all(isinstance(p, dict) for p in passes):
            raise ApiError(400, 'passes must be a list of {"program_ids": [id, id], "carrier_id": id, "fingerprint": text}')
        db = self.ctx.db
        done: dict[tuple[int, int], list] = {}              # in the order of the request, each pair once
        given: list[dict] = []
        with self._saving():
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
                    now, both = serialize.now_iso(), [org.programs[p] for p in pair]
                    done[pair] = self._provider_changes(before, pair)
                    db.x("INSERT OR REPLACE INTO team_links(low_id, high_id, providers, noted_at) VALUES(?,?,?,?)",
                         (*pair, policy.providers(*both), now))
                    # Also when only the provider has changed, for both: the user can take that back, too.
                    db.x("INSERT OR REPLACE INTO team_reach(low_id, high_id, fingerprint, confirmed_at) VALUES(?,?,?,?)",
                         (*pair, shown, now))
                # Confirmed already, from another tab: nothing to do.
                elif not self._is_confirmed(org, pair) and not before.linked(*pair):
                    raise ApiError(409, f"{names} no longer need a confirmation.", code="reach_changed")
            after = Policy(load(db))
            given += [entry for item in passes for entry in (self._give(before, after, item),) if entry is not None]
            if given and self._messages is not None:
                self._messages.recheck(Policy(load(db)))
            gained, _ = _compare(before.links(), after.links())
        for pair, changed in done.items():
            self.ctx.audit.log("user", "team.reach_confirmed", {
                "program_ids": list(pair), "slugs": [org.programs[p].slug for p in pair],
                "differs": [d["what"] for d in policy.differences(*(org.programs[p].reach for p in pair))],
                **({"provider_changed": changed} if changed else {})})
        for entry in given:
            self.ctx.audit.log("user", "team.pass", entry)
        self.refresh()
        out = {"revision": revision(db), "confirmed": [list(pair) for pair in done], "links": {"gained": gained}}
        if passes:
            out["passes"] = [{"carrier": entry["carrier"], "program_ids": entry["program_ids"]} for entry in given]
        return out

    def settings(self, data: dict) -> dict:
        """PUT /api/teams/settings. Switching off always works. Switching on needs the page to see and stop messages,
        and the user's word that they know the ``OPEN_ROUTES``; its preview has them and the links that will be open."""
        db = self.ctx.db
        dry_run = as_bool(data, "dry_run")
        accepted = as_bool(data, "accept_open_routes")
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
                    if on and OPEN_ROUTES and not accepted and not dry_run:
                        raise ApiError(409, "Programs can still reach each other in other ways. Confirm that you know them "
                                            "before you switch messages on.", code="open_routes")
                    db.set_setting(KEY_ENABLED, "1" if on else None)
                    detail["enabled"] = on
                    if on and OPEN_ROUTES:
                        detail["accepted_open_routes"] = [route["id"] for route in OPEN_ROUTES]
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
                if dry_run and on:
                    out.update(links=self.links()["links"], open_routes=[dict(route) for route in OPEN_ROUTES])
                if dry_run:
                    raise _Preview
        except _Preview:
            out["revision"] = revision(db)
            return out
        if detail:
            self.ctx.audit.log("user", "team.settings", detail)
            if self._messages is not None:
                self._messages.poke()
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
            if self._messages is not None and db.one("SELECT 1 AS n FROM team_messages WHERE state='waiting' AND via != '[]' LIMIT 1"):
                with db.tx():
                    self._messages.missing_passes(Policy(load(db)), ask=True)
            mark, needs_you = self._current()
            known, self._mark = self._mark, mark
            if known is not None and mark != known:
                self.ctx.events.publish("teams.updated", {"revision": mark[0], "enabled": mark[1], "needs_you": needs_you})
                if self._messages is not None:
                    self._messages.poke()       # something that waited may be open now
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
