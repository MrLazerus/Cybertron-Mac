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
# Written by the server only: a request ended without a reply. Not in KINDS, because no rule is about it.
OUTCOME = "outcome"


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


def digest(value: Any) -> str:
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
    # What one program can use and another cannot. Each starts with the id of the resource: what is shared
    # with both is the same for both, and what belongs to one of them never is.
    tools: tuple[tuple[int, str, str], ...] = ()                    # command MCP servers: (id, name, digest)
    credentials: tuple[tuple[int, str, tuple[str, ...]], ...] = ()  # secrets: (id, name, names of the variables)


@dataclass(frozen=True)
class Program:
    id: int
    slug: str = ""
    name: str = ""
    created_at: str | None = None
    reach: Reach = Reach()
    model: str = ""                         # shown to the user, never compared

    @cached_property
    def digest(self) -> str:
        """Identity of this program with its reach; worked out once, because every pair needs it. The
        slug and the creation time are part of it: the id of a deleted program can be given to a new one."""
        reach = self.reach
        # The last two came later. Left out when empty, so that a confirmation from before them still counts.
        more = [reach.tools, reach.credentials] if reach.tools or reach.credentials else []
        return digest([self.id, self.slug, self.created_at, reach.internet, reach.sudo, reach.local_network, reach.mcp,
                        reach.approval, reach.provider, *more])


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
    paused: bool = False                    # by the user; holds everything below it too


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
    noted: dict[tuple[int, int], str] | None = None
    # ^ for each pair with a link: ``providers`` of the two when the user last allowed or confirmed it.
    #   None: nobody keeps these notes (only in tests)
    exposure: dict[int, set[int]] = field(default_factory=dict)     # program -> whose text it has ever read
    passes: dict[tuple[int, int, int], tuple[str, str]] = field(default_factory=dict)
    # ^ (lower id, higher id, carrier) -> (fingerprint, when given; "" = only asked for)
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
    lasting: bool = False                   # no, and nothing the user could confirm would make it a yes

    def __bool__(self) -> bool:
        return self.ok                      # so that ``if policy.decide(...)`` cannot mean "there was an answer"


@dataclass(frozen=True)
class Stopped:
    """A program that may write to ``receiver``, but not text it has read from ``origin``."""
    carrier: int
    origin: int
    receiver: int
    reason: str                             # denied | confirm


# -- reach ---------------------------------------------------------------------------------------
def differences(a: Reach, b: Reach) -> list[dict]:
    """``[{"what", "values": [of a, of b]}]`` for everything that differs."""
    out = []
    for what in ("internet", "sudo", "local_network", "mcp", "approval", "provider", "tools", "credentials"):
        one, two = getattr(a, what), getattr(b, what)
        if one != two:
            if what == "provider":
                one, two = (provider_dict(p) for p in (one, two))
            elif what == "tools":
                one, two = ([{"resource_id": t[0], "name": t[1]} for t in side] for side in (one, two))
            elif what == "credentials":
                one, two = ([{"resource_id": c[0], "name": c[1], "variables": list(c[2])} for c in side] for side in (one, two))
            elif isinstance(one, tuple):
                one, two = list(one), list(two)
            out.append({"what": what, "values": [one, two]})
    return out


def provider_dict(provider: Any) -> dict:
    return {"protocol": provider[0], "address": provider[1]}


def providers(a: Program, b: Program) -> str:
    """Where the models of the two are, in the form kept in ``Org.noted``."""
    return json.dumps([list(p.reach.provider) for p in sorted((a, b), key=lambda p: p.id)], default=str)


def pair(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a < b else (b, a)


def fingerprint(a: Program, b: Program) -> str:
    """Identity of "these two programs with this reach", in either order."""
    return digest([p.digest for p in sorted((a, b), key=lambda p: p.id)])


# -- structure -----------------------------------------------------------------------------------
def unit_reports(org: Org, unit: Unit) -> set[int]:
    """Whom the manager of this unit oversees through it: its members and the managers of the units
    directly below. A unit below without a manager is overseen by nobody."""
    people = set(unit.members) | {u.manager_id for u in org.units.values() if u.parent_id == unit.id}
    return people - {None, unit.manager_id}


def units_below(org: Org, unit: Unit) -> list[Unit]:
    """The unit itself and everything below it. Also safe while units are part of each other."""
    found, todo = {unit.id: unit}, [unit]
    while todo:
        above = todo.pop()
        for below in org.units.values():
            if below.parent_id == above.id and below.id not in found:
                found[below.id] = below
                todo.append(below)
    return list(found.values())


def paused_by(org: Org) -> dict[int, list[str]]:
    """``{program: names of the paused units that cover it}``: a paused unit covers its members, its
    manager and everything below it."""
    out: dict[int, list[str]] = {}
    for unit in org.units.values():
        if unit.paused:
            people = {p for below in units_below(org, unit) for p in (*below.members, below.manager_id)} - {None}
            for program_id in people:
                out.setdefault(program_id, []).append(unit.name)
    return out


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
        self._carried: dict[tuple[int, int, str], str] = {}
        self._pass_prints: dict[tuple[int, int], str] = {}
        self._writes: dict[int, dict[int, tuple[str, ...]]] = {}
        self._stopped: dict[tuple[int, int], list[Stopped]] = {}
        self._cuts: list[tuple[int, set[int], set[int]]] | None = None      # (id, from, to) of every deny rule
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

    def linked(self, a: int, b: int) -> bool:
        """Steps 2 and 3 allow something between the two, in one direction or the other."""
        return any(self._granted(*ends, kind) for ends in ((a, b), (b, a)) for kind in SENDABLE)

    def linked_pairs(self) -> set[tuple[int, int]]:
        return {pair(sender, receiver) for sender in self._bit for receiver, _ in self._kinds_from(sender)}

    def provider_changed(self, a: int, b: int) -> bool:
        """A link whose text goes to another provider than when the user allowed it, for example from a
        local model to one in the cloud. Also a link that nobody noted one for: an older version made it."""
        noted, key = self.org.noted, pair(a, b)
        if noted is None or noted.get(key) == providers(self.org.programs[a], self.org.programs[b]):
            return False
        return self.linked(a, b)

    def needs_confirmation(self, a: int, b: int) -> bool:
        """The two differ in reach, and the user has not confirmed exactly this difference; or one of them
        has another provider than when the user last looked at their link."""
        key = pair(a, b)
        if key not in self._unconfirmed:
            one, two = self.org.programs[key[0]], self.org.programs[key[1]]
            stored = self.org.confirmed.get(key)
            self._unconfirmed[key] = (one.reach != two.reach and not (
                stored is not None and bool(stored[1]) and stored[0] == fingerprint(one, two))) or self.provider_changed(*key)
        return self._unconfirmed[key]

    def decide(self, sender: int, receiver: int, kind: str, via: Iterable[int], *, request: str | None = None,
               preview: bool = False) -> Decision:
        """May ``sender`` send ``receiver`` a message of this kind? ``via``: the other programs whose
        text it may carry; it has no default, so that nobody forgets it. ``request``: for a reply, the
        kind of what it answers; without it, any request will do. ``preview`` leaves out the switch, and
        nothing else: the user sets up the organisation while messaging is off."""
        org = self.org
        # 1. messaging is off, or something cannot be read
        if org.problems:
            return Decision(False, "unreadable", org.problems[0])
        if not org.enabled and not preview:
            return Decision(False, "off", "Messages between programs are switched off.")
        if kind not in KINDS:
            return Decision(False, "unknown", "This kind of message does not exist.", lasting=True)
        if sender not in org.programs or receiver not in org.programs:
            return Decision(False, "unknown", "No such program.", lasting=True)
        if sender == receiver:
            return Decision(False, "same_program", "A program does not send messages to itself.", lasting=True)
        names = {"sender": org.programs[sender].name, "receiver": org.programs[receiver].name, "kind": kind}
        # 2. a deny rule
        if self._has(self._deny, kind, sender, receiver):
            return Decision(False, "denied", "A rule forbids it.", rule_id=self._rule(DENY, sender, receiver, kind),
                            lasting=True)
        # 3. nothing allows it
        if not (self._granted(receiver, sender, request) if kind == REPLY and request in REQUESTS
                else self._granted(sender, receiver, kind)):
            return Decision(False, "not_allowed", "No rule and no unit allows %(sender)s to send %(receiver)s a "
                                                  "%(kind)s." % names, lasting=True)
        # 4. a difference in reach
        if self.needs_confirmation(sender, receiver):
            return Decision(False, "confirm", "%(sender)s and %(receiver)s do not have the same access. This needs "
                                              "your confirmation." % names)
        # 5. text of a third program that may not get there, unless the user gave the sender a pass. One
        # that a rule forbids is named first: that does not wait for a confirmation.
        stopped = {}
        for origin in via:
            reason = self.carried(sender, origin, receiver, kind)
            if reason:
                stopped.setdefault(reason, origin)
        if stopped:
            origin = stopped.get("denied", stopped.get("confirm"))
            return Decision(False, "passed_on", "It may carry text from a program that may not reach "
                                                "%(receiver)s." % names, origin_id=origin, lasting="denied" in stopped)
        # 6. yes
        rule_id, unit_id = self._source(sender, receiver, kind)
        return Decision(True, "allowed", "A rule allows it." if rule_id is not None else
                        "The unit %s allows it." % org.units[unit_id].name if unit_id is not None else "Allowed.",
                        rule_id=rule_id, unit_id=unit_id)

    def carried(self, carrier: int, origin: int, receiver: int, kind: str) -> str:
        """Why ``carrier`` may not send ``receiver`` text it has read from ``origin``: "denied" (a rule),
        "confirm" (the user can still allow it), or "" when it may. A reply counts as a note here."""
        if origin in (carrier, receiver):
            return ""                       # its own text, or the receiver's coming back
        why = self._blocked(origin, receiver, kind)
        return "" if why and self.has_pass(carrier, origin, receiver) else why

    def _blocked(self, origin: int, receiver: int, kind: str) -> str:
        """The same for a carrier without a pass."""
        kind = NOTE if kind == REPLY else kind
        key = (origin, receiver, kind)
        if key not in self._carried:
            if origin not in self.org.programs:
                why = "denied"              # nobody knows any more whose text it was
            # What it may send there itself may also be passed on. A missing allow rule does not matter.
            # A deny rule does, whatever kinds it lists: otherwise a forbidden note could travel on as a
            # question.
            elif not self._granted(origin, receiver, kind) and any(
                    self._has(self._deny, k, origin, receiver) for k in KINDS):
                why = "denied"
            else:
                why = "confirm" if self.needs_confirmation(origin, receiver) else ""
            self._carried[key] = why
        return self._carried[key]

    # -- passes ---------------------------------------------------------------------------------
    def pass_fingerprint(self, a: int, b: int) -> str:
        """What a pass between the two is for: their reach, and the rules that forbid something between
        them. It ends when one of these changes, also when a cut is undone and made again."""
        key = pair(a, b)
        if key not in self._pass_prints:
            one, two = key
            if self._cuts is None:
                self._cuts = [(r.id, self.people(r.source), self.people(r.target)) for r in self.org.rules if r.effect == DENY]
            cuts = sorted(rule_id for rule_id, source, target in self._cuts
                          if (one in source and two in target) or (two in source and one in target))
            self._pass_prints[key] = digest([fingerprint(self.org.programs[one], self.org.programs[two]), cuts])
        return self._pass_prints[key]

    def has_pass(self, carrier: int, a: int, b: int) -> bool:
        stored = self.org.passes.get((*pair(a, b), carrier))
        return (stored is not None and bool(stored[1]) and a in self.org.programs and b in self.org.programs
                and stored[0] == self.pass_fingerprint(a, b))

    def writes(self, sender: int) -> dict[int, tuple[str, ...]]:
        """Whom a program may send text to, and in what kinds, also once the user has confirmed what waits.
        With replies, because they carry text too."""
        if sender not in self._writes:
            kinds = dict(self._kinds_from(sender))
            for asker in self._bit:
                if (any(self._granted(asker, sender, kind) for kind in REQUESTS)
                        and not self._has(self._deny, REPLY, sender, asker)):
                    kinds[asker] = (*kinds.get(asker, ()), REPLY)
            self._writes[sender] = dict(sorted(kinds.items()))
        return self._writes[sender]

    def stopped(self, exposure: dict[int, Iterable[int]] | None = None) -> list[Stopped]:
        """Every program that may write to another one, but for what it has read from a third one. ``exposure``:
        whose text each program has; without it, what they have really read."""
        found = []
        for carrier, origins in sorted((self.org.exposure if exposure is None else exposure).items()):
            if carrier not in self._bit:
                continue
            for origin in sorted(set(origins) & self._bit.keys() - {carrier}):
                found += [s for s in self._stops(carrier, origin) if not self.has_pass(carrier, origin, s.receiver)]
        return found

    def _stops(self, carrier: int, origin: int) -> list[Stopped]:
        """The same for one origin and without regard to passes. Kept, because with many programs the question comes
        again for every link that waits."""
        key = (carrier, origin)
        if key not in self._stopped:
            self._stopped[key] = found = []
            for receiver, kinds in self.writes(carrier).items():
                why = {self._blocked(origin, receiver, kind) for kind in kinds} - {""} if receiver != origin else ()
                if why:
                    found.append(Stopped(carrier, origin, receiver, "denied" if "denied" in why else "confirm"))
        return self._stopped[key]

    def may_need_pass(self, carrier: int, a: int, b: int) -> bool:
        """Could ``carrier`` have text of one of the two and write to the other, and is that stopped? It has
        such text when it has read some, or when a link lets it read some, from the one who wrote it or from
        somebody who has read it; also a link that still waits for the user, because the passes are given
        together with the confirmation."""
        if carrier in (a, b) or not {carrier, a, b} <= self._bit.keys():
            return False
        read = self.org.exposure.get(carrier, ())
        return any((origin in read or carrier in self.writes(origin) or any(
            origin in others and carrier in self.writes(writer) for writer, others in self.org.exposure.items())) and any(
            self._blocked(origin, receiver, kind) for kind in self.writes(carrier).get(receiver, ()))
            for origin, receiver in ((a, b), (b, a)))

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
