"""Who may send what to whom (SPEC Deviations "Program teams").

Pure logic: ``teams.py`` reads the organisation from the database into an ``Org``, and
``Policy(org).decide(sender, receiver, kind, via)`` answers every question about it. Previews, the
list of links and "check a pair" use the same object, so they cannot disagree with it.

The default is no. A value this version does not know (a kind, an effect, a template written by a
newer one) is never guessed: it ends up in ``Org.problems``, and then the answer is no for everybody.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Iterable

PROGRAM, UNIT = "program", "unit"
SUBJECTS = (PROGRAM, UNIT)
ALLOW, DENY = "allow", "deny"
EFFECTS = (ALLOW, DENY)
NOTE, QUESTION, TASK, REPLY = "note", "question", "task", "reply"
KINDS = (NOTE, QUESTION, TASK, REPLY)
# What an allow rule can list. A reply needs no right of its own: it belongs to a question or a task.
SENDABLE = (NOTE, QUESTION, TASK)
REQUESTS = (QUESTION, TASK)


@dataclass(frozen=True)
class Template:
    to_report: tuple[str, ...] = ()         # from the manager to a direct report
    to_manager: tuple[str, ...] = ()        # from a direct report to the manager
    between: tuple[str, ...] = ()           # between two members


TEMPLATES = {
    "managers_peers": Template((NOTE, QUESTION, TASK), (NOTE, QUESTION), (NOTE, QUESTION)),
    "managers": Template((NOTE, QUESTION, TASK), (NOTE, QUESTION)),
    "none": Template(),
}
DEFAULT_TEMPLATE = "managers_peers"


def _digest(value: Any) -> str:
    # default=str: a damaged database can hold bytes where text belongs. They must differ, not fail.
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Reach:
    """What a program can get at. Two programs that differ here need the user's confirmation."""

    internet: bool = False
    sudo: bool = False
    local_network: tuple[str, ...] = ()
    mcp: tuple[str, ...] = ()               # addresses of its enabled HTTP MCP servers
    approval: str = "auto"                  # "ask" only while no tool that acts is always allowed
    provider: tuple[str, str] = ("", "")    # protocol and address of the provider it really uses


@dataclass(frozen=True)
class Program:
    id: int
    slug: str = ""
    name: str = ""
    created_at: str | None = None
    reach: Reach = Reach()

    @cached_property
    def digest(self) -> str:
        """Identity of this program with its reach; worked out once, because every pair needs it. The
        slug and the creation time are part of it: the id of a deleted program can be given to a new one."""
        reach = self.reach
        return _digest([self.id, self.slug, self.created_at, reach.internet, reach.sudo, reach.local_network, reach.mcp,
                        reach.approval, reach.provider])


@dataclass(frozen=True)
class Unit:
    id: int
    name: str = ""
    parent_id: int | None = None
    manager_id: int | None = None
    template: str = DEFAULT_TEMPLATE
    members: tuple[int, ...] = ()
    purpose: str = ""
    position: int = 0


@dataclass(frozen=True)
class Rule:
    id: int
    effect: str
    source: tuple[str, int]                 # (program | unit, id)
    target: tuple[str, int]
    kinds: tuple[str, ...] = KINDS
    created_at: str | None = None


@dataclass
class Org:
    programs: dict[int, Program] = field(default_factory=dict)
    units: dict[int, Unit] = field(default_factory=dict)
    rules: list[Rule] = field(default_factory=list)
    confirmed: dict[tuple[int, int], tuple[str, str]] = field(default_factory=dict)
    # ^ (lower id, higher id) -> (fingerprint, when confirmed; "" = only asked for)
    enabled: bool = False
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Decision:
    ok: bool
    reason: str         # allowed | off | unreadable | unknown | same_program | denied | not_allowed | confirm | passed_on
    text: str
    rule_id: int | None = None
    unit_id: int | None = None              # the unit whose template allowed it
    origin_id: int | None = None            # passed_on: the program whose text may not get there

    def __bool__(self) -> bool:
        return self.ok                      # so that ``if policy.decide(...)`` cannot mean "there was an answer"


# -- reach ---------------------------------------------------------------------------------------
def differences(a: Reach, b: Reach) -> list[dict]:
    """``[{"what", "values": [of a, of b]}]`` for everything that differs."""
    out = []
    for what in ("internet", "sudo", "local_network", "mcp", "approval", "provider"):
        one, two = getattr(a, what), getattr(b, what)
        if one != two:
            if what == "provider":
                one, two = ({"protocol": p[0], "address": p[1]} for p in (one, two))
            elif isinstance(one, tuple):
                one, two = list(one), list(two)
            out.append({"what": what, "values": [one, two]})
    return out


def pair(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a < b else (b, a)


def fingerprint(a: Program, b: Program) -> str:
    """Identity of "these two programs with this reach", in either order."""
    return _digest([p.digest for p in sorted((a, b), key=lambda p: p.id)])


# -- structure -----------------------------------------------------------------------------------
def unit_reports(org: Org, unit: Unit) -> set[int]:
    """Whom the manager of this unit oversees through it: its members and the managers of the units
    directly below. A unit below without a manager is overseen by nobody."""
    people = set(unit.members) | {u.manager_id for u in org.units.values() if u.parent_id == unit.id}
    return people - {None, unit.manager_id}


def unit_level(org: Org, unit: Unit) -> int | None:
    """1 for a unit at the top; None when its parents form a loop."""
    seen, level = {unit.id}, 1
    while unit.parent_id is not None and unit.parent_id in org.units:
        unit = org.units[unit.parent_id]
        if unit.id in seen:
            return None
        seen.add(unit.id)
        level += 1
    return level


def unit_loop(org: Org) -> Unit | None:
    """A unit that is, directly or through others, part of itself."""
    return next((u for u in org.units.values() if unit_level(org, u) is None), None)


def manager_loop(org: Org) -> list[int] | None:
    """Program ids of managers that oversee each other in a circle, or None."""
    below: dict[int, set[int]] = {}
    for unit in org.units.values():
        if unit.manager_id is not None:
            below.setdefault(unit.manager_id, set()).update(unit_reports(org, unit))
    done: set[int] = set()
    for start in below:
        path: list[int] = []
        stack = [(start, iter(sorted(below[start])))] if start not in done else []
        if stack:
            path.append(start)
        while stack:
            person, reports = stack[-1]
            step = next(reports, None)
            if step is None:
                stack.pop()
                path.pop()
                done.add(person)
            elif step in path:
                return path[path.index(step):]
            elif step in below and step not in done:
                path.append(step)
                stack.append((step, iter(sorted(below[step]))))
    return None


# -- the check ------------------------------------------------------------------------------------
class Policy:
    """The rules, templates and confirmations of one ``Org``, ready to be asked. Who may send a kind
    to whom is kept as one integer per sender, with one bit per receiver: the list of all links is
    worked out on every change, and there can be hundreds of rules between whole units."""

    def __init__(self, org: Org):
        self.org = org
        self._bit = {program_id: 1 << n for n, program_id in enumerate(sorted(org.programs))}
        self._allow = {kind: dict.fromkeys(self._bit, 0) for kind in SENDABLE}
        self._deny = {kind: dict.fromkeys(self._bit, 0) for kind in KINDS}
        self._unconfirmed: dict[tuple[int, int], bool] = {}
        for rule in org.rules:
            table = self._allow if rule.effect == ALLOW else self._deny
            self._grant(table, self.people(rule.source), self.people(rule.target), rule.kinds)
        for unit in org.units.values():
            template = TEMPLATES.get(unit.template)
            if template is None:
                continue                    # in org.problems, so nothing is allowed anyway
            if unit.manager_id is not None:
                reports = unit_reports(org, unit)
                self._grant(self._allow, {unit.manager_id}, reports, template.to_report)
                self._grant(self._allow, reports, {unit.manager_id}, template.to_manager)
            self._grant(self._allow, unit.members, unit.members, template.between)

    def _grant(self, table: dict, sources: Iterable[int], targets: Iterable[int], kinds: Iterable[str]) -> None:
        bits = 0
        for target in targets:
            bits |= self._bit.get(target, 0)
        for source in sources:
            if source in self._bit:
                for kind in kinds:
                    if kind in table:
                        table[kind][source] |= bits & ~self._bit[source]

    def people(self, subject: tuple[str, int]) -> set[int]:
        """The programs a rule means: one program, or a unit's manager and direct members."""
        kind, ref = subject
        if kind == PROGRAM:
            return {ref}
        unit = self.org.units.get(ref)
        return set() if unit is None else (set(unit.members) | {unit.manager_id}) - {None}

    def _has(self, table: dict, kind: str, sender: int, receiver: int) -> bool:
        return bool(table[kind][sender] & self._bit[receiver])

    def _granted(self, sender: int, receiver: int, kind: str) -> bool:
        """A rule or template allows it and no deny rule forbids it. A reply is allowed by whatever
        allows the question or task it answers (deny rules for the reply itself: step 2)."""
        if kind == REPLY:
            return any(self._granted(receiver, sender, k) for k in REQUESTS)
        return self._has(self._allow, kind, sender, receiver) and not self._has(self._deny, kind, sender, receiver)

    def needs_confirmation(self, a: int, b: int) -> bool:
        """The two differ in reach, and the user has not confirmed exactly this difference."""
        key = pair(a, b)
        if key not in self._unconfirmed:
            one, two = self.org.programs[key[0]], self.org.programs[key[1]]
            stored = self.org.confirmed.get(key)
            self._unconfirmed[key] = one.reach != two.reach and not (
                stored is not None and bool(stored[1]) and stored[0] == fingerprint(one, two))
        return self._unconfirmed[key]

    def decide(self, sender: int, receiver: int, kind: str, via: Iterable[int], *, preview: bool = False) -> Decision:
        """May ``sender`` send ``receiver`` a message of this kind? ``via``: the other programs whose
        text it may carry; it has no default, so that nobody forgets it. ``preview`` leaves out the
        switch, and nothing else: the user sets up the organisation while messaging is off."""
        org = self.org
        # 1. messaging is off, or something cannot be read
        if org.problems:
            return Decision(False, "unreadable", org.problems[0])
        if not org.enabled and not preview:
            return Decision(False, "off", "Messages between programs are switched off.")
        if kind not in KINDS:
            return Decision(False, "unknown", "This kind of message does not exist.")
        if sender not in org.programs or receiver not in org.programs:
            return Decision(False, "unknown", "No such program.")
        if sender == receiver:
            return Decision(False, "same_program", "A program does not send messages to itself.")
        names = {"sender": org.programs[sender].name, "receiver": org.programs[receiver].name, "kind": kind}
        # 2. a deny rule
        if self._has(self._deny, kind, sender, receiver):
            return Decision(False, "denied", "A rule forbids it.", rule_id=self._rule(DENY, sender, receiver, kind))
        # 3. nothing allows it
        if not self._granted(sender, receiver, kind):
            return Decision(False, "not_allowed", "No rule and no unit allows %(sender)s to send %(receiver)s a "
                                                  "%(kind)s." % names)
        # 4. a difference in reach
        if self.needs_confirmation(sender, receiver):
            return Decision(False, "confirm", "%(sender)s and %(receiver)s do not have the same access. This needs "
                                              "your confirmation." % names)
        # 5. text of a third program that may not get there. A reply counts as a note here.
        for origin in via:
            if origin in (sender, receiver):
                continue                    # its own text, or the receiver's coming back
            if not self._may_pass_on(origin, receiver, NOTE if kind == REPLY else kind):
                return Decision(False, "passed_on", "It may carry text from a program that may not reach "
                                                    "%(receiver)s." % names, origin_id=origin)
        # 6. yes
        rule_id, unit_id = self._source(sender, receiver, kind)
        return Decision(True, "allowed", "A rule allows it." if rule_id is not None else
                        "The unit %s allows it." % org.units[unit_id].name if unit_id is not None else "Allowed.",
                        rule_id=rule_id, unit_id=unit_id)

    def _may_pass_on(self, origin: int, receiver: int, kind: str) -> bool:
        if origin not in self.org.programs:
            return False                    # nobody knows any more whose text it was
        if self.needs_confirmation(origin, receiver):
            return False
        # What it may send there itself may also be passed on. A missing allow rule does not matter.
        # A deny rule does, whatever kinds it lists: otherwise a forbidden note could travel on as a
        # question.
        return self._granted(origin, receiver, kind) or not any(
            self._has(self._deny, k, origin, receiver) for k in KINDS)

    def _rule(self, effect: str, sender: int, receiver: int, kind: str) -> int | None:
        return next((r.id for r in self.org.rules if r.effect == effect and kind in r.kinds
                     and sender in self.people(r.source) and receiver in self.people(r.target)), None)

    def _source(self, sender: int, receiver: int, kind: str) -> tuple[int | None, int | None]:
        """(rule id, unit id) of what allows it: the first rule, else the first unit."""
        if kind == REPLY:
            request = next(k for k in REQUESTS if self._granted(receiver, sender, k))
            return self._source(receiver, sender, request)
        rule_id = self._rule(ALLOW, sender, receiver, kind)
        if rule_id is not None:
            return rule_id, None
        for unit in self.org.units.values():
            template = TEMPLATES[unit.template]
            reports = unit_reports(self.org, unit)
            if ((kind in template.to_report and sender == unit.manager_id and receiver in reports)
                    or (kind in template.to_manager and receiver == unit.manager_id and sender in reports)
                    or (kind in template.between and sender in unit.members and receiver in unit.members)):
                return None, unit.id
        return None, None

    # -- all pairs ------------------------------------------------------------------------------
    def links(self) -> dict[tuple[int, int], tuple[str, ...]]:
        """``{(sender, receiver): kinds}`` of everything ``decide(..., (), preview=True)`` allows,
        without replies. Empty while something cannot be read."""
        out: dict[tuple[int, int], tuple[str, ...]] = {}
        if self.org.problems:
            return out
        for sender in self._bit:
            for receiver, kinds in self._kinds_from(sender):
                if not self.needs_confirmation(sender, receiver):
                    out[(sender, receiver)] = kinds
        return out

    def _kinds_from(self, sender: int) -> list[tuple[int, tuple[str, ...]]]:
        """Receivers that steps 2 and 3 allow, with the kinds."""
        per_kind = [(kind, self._allow[kind][sender] & ~self._deny[kind][sender]) for kind in SENDABLE]
        if not any(bits for _, bits in per_kind):
            return []
        found = ((receiver, tuple(kind for kind, bits in per_kind if bits & bit)) for receiver, bit in self._bit.items())
        return [(receiver, kinds) for receiver, kinds in found if kinds]

    def waiting(self) -> list[tuple[int, int]]:
        """Pairs (lower id first) between which something is allowed but for the confirmation. Also
        while something else cannot be read: repairing that must not hide what waits."""
        return sorted({pair(sender, receiver) for sender in self._bit for receiver, _ in self._kinds_from(sender)
                       if self.needs_confirmation(sender, receiver)})
