"""Who may send what to whom (server/cybertron/team_policy.py): every step of the check, in its order,
without a database or a server. What is stored and the routes: test_team_api.py."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_foundation_support  # noqa: E402,F401 - puts server/ and common/ on sys.path

from cybertron import runtime, teams  # noqa: E402
from cybertron.team_policy import (  # noqa: E402
    ALLOW, DENY, KINDS, NOTE, PROGRAM, QUESTION, REPLY, SENDABLE, TASK, TEMPLATES, UNIT, Org, Policy, Program, Reach,
    Rule, Unit, differences, fingerprint, manager_loop, pair, unit_level, unit_loop, unit_reports,
)
from cybertron_common.toolspecs import TOOL_NAMES  # noqa: E402

NOVA, IRIS, ATLAS, SCOUT = 1, 2, 3, 4
NAMES = {NOVA: "Nova", IRIS: "Iris", ATLAS: "Atlas", SCOUT: "Scout"}


def org(*, rules=(), units=(), reach=None, confirmed=None, enabled=True, problems=()):
    programs = {i: Program(i, name.lower(), name, "2027-01-01T00:00:0%dZ" % i, (reach or {}).get(i, Reach()))
                for i, name in NAMES.items()}
    return Org(programs=programs, units={u.id: u for u in units}, rules=list(rules), confirmed=dict(confirmed or {}),
               enabled=enabled, problems=list(problems))


def rule(effect, source, target, kinds=KINDS, rule_id=1):
    """A rule between programs (ids) or units (("unit", id))."""
    ends = [end if isinstance(end, tuple) else (PROGRAM, end) for end in (source, target)]
    return Rule(rule_id, effect, ends[0], ends[1], tuple(kinds))


def confirmed(organisation, a, b, at="2027-01-01T00:00:00Z"):
    """The stored confirmation for two programs as they are now."""
    low, high = pair(a, b)
    return {(low, high): (fingerprint(organisation.programs[low], organisation.programs[high]), at)}


class Case(unittest.TestCase):
    def reasons(self, organisation, sender, receiver, via=(), **options):
        rules = Policy(organisation)
        return {kind: rules.decide(sender, receiver, kind, via, **options).reason for kind in KINDS}

    def reason(self, organisation, sender, receiver, kind, via=(), **options):
        answer = Policy(organisation).decide(sender, receiver, kind, via, **options)
        self.assertEqual(answer.ok, answer.reason == "allowed")
        self.assertTrue(answer.text)
        return answer.reason


class StepTests(Case):
    def test_the_default_is_no(self):
        for organisation in (org(), org(units=[Unit(1, "Coding")]), org(units=[Unit(1, "Coding", members=(NOVA,))])):
            self.assertEqual(set(self.reasons(organisation, NOVA, IRIS).values()), {"not_allowed"})
            self.assertEqual(Policy(organisation).links(), {})

    def test_step_1_switched_off(self):
        organisation = org(rules=[rule(ALLOW, NOVA, IRIS, [NOTE])], enabled=False)
        self.assertEqual(self.reason(organisation, NOVA, IRIS, NOTE), "off")
        # A preview leaves out the switch and nothing else.
        self.assertEqual(self.reason(organisation, NOVA, IRIS, NOTE, preview=True), "allowed")
        self.assertEqual(self.reason(organisation, NOVA, IRIS, TASK, preview=True), "not_allowed")
        self.assertEqual(self.reason(organisation, IRIS, NOVA, NOTE, preview=True), "not_allowed")
        self.assertEqual(Policy(organisation).links(), {(NOVA, IRIS): (NOTE,)})

    def test_step_1_one_unreadable_row_stops_everything(self):
        organisation = org(rules=[rule(ALLOW, NOVA, IRIS, SENDABLE)], problems=["Rule 9 cannot be read."])
        for preview in (False, True):
            self.assertEqual(self.reason(organisation, NOVA, IRIS, NOTE, preview=preview), "unreadable")
        self.assertEqual(Policy(organisation).links(), {})

    def test_step_2_deny_beats_allow_for_its_pair_kind_and_direction(self):
        organisation = org(rules=[rule(ALLOW, NOVA, IRIS, SENDABLE, 1), rule(ALLOW, IRIS, NOVA, SENDABLE, 2),
                                  rule(DENY, NOVA, IRIS, [TASK], 3)])
        self.assertEqual(self.reasons(organisation, NOVA, IRIS),
                         {NOTE: "allowed", QUESTION: "allowed", TASK: "denied", REPLY: "allowed"})
        self.assertEqual(Policy(organisation).decide(NOVA, IRIS, TASK, ()).rule_id, 3)
        self.assertEqual(set(self.reasons(organisation, IRIS, NOVA).values()), {"allowed"})

    def test_step_3_a_rule_goes_in_one_direction(self):
        organisation = org(rules=[rule(ALLOW, NOVA, IRIS, [NOTE, QUESTION], 7)])
        answer = Policy(organisation).decide(NOVA, IRIS, QUESTION, ())
        self.assertEqual((answer.ok, answer.rule_id, answer.unit_id), (True, 7, None))
        # The same two again for another kind: the answer names the rule that lists it.
        organisation.rules.append(rule(ALLOW, NOVA, IRIS, [TASK], 8))
        self.assertEqual(Policy(organisation).decide(NOVA, IRIS, TASK, ()).rule_id, 8)
        organisation.rules.pop()
        self.assertEqual(self.reasons(organisation, NOVA, IRIS)[TASK], "not_allowed")
        # Iris may only answer what Nova may ask.
        self.assertEqual(self.reasons(organisation, IRIS, NOVA),
                         {NOTE: "not_allowed", QUESTION: "not_allowed", TASK: "not_allowed", REPLY: "allowed"})

    def test_step_3_a_note_does_not_allow_a_reply(self):
        organisation = org(rules=[rule(ALLOW, NOVA, IRIS, [NOTE])])
        self.assertEqual(self.reason(organisation, IRIS, NOVA, REPLY), "not_allowed")

    def test_a_reply_can_be_denied_by_itself(self):
        organisation = org(rules=[rule(ALLOW, NOVA, IRIS, [TASK], 1), rule(DENY, IRIS, NOVA, [REPLY], 2)])
        self.assertEqual(self.reason(organisation, NOVA, IRIS, TASK), "allowed")
        self.assertEqual(self.reason(organisation, IRIS, NOVA, REPLY), "denied")

    def test_a_reply_ends_with_the_right_to_ask(self):
        organisation = org(rules=[rule(ALLOW, NOVA, IRIS, [QUESTION], 1), rule(DENY, NOVA, IRIS, [QUESTION], 2)])
        self.assertEqual(self.reason(organisation, IRIS, NOVA, REPLY), "not_allowed")

    def test_step_4_a_difference_in_reach_needs_a_confirmation(self):
        allow = [rule(ALLOW, NOVA, IRIS, SENDABLE)]
        reach = {NOVA: Reach(internet=True), IRIS: Reach(internet=False)}
        organisation = org(rules=allow, reach=reach)
        self.assertEqual(self.reasons(organisation, NOVA, IRIS),
                         {NOTE: "confirm", QUESTION: "confirm", TASK: "confirm", REPLY: "not_allowed"})
        self.assertEqual(Policy(organisation).links(), {})
        self.assertEqual(Policy(organisation).waiting(), [(NOVA, IRIS)])
        # One confirmation is for both directions: answers carry text back.
        yes = org(rules=allow, reach=reach, confirmed=confirmed(organisation, IRIS, NOVA))
        self.assertEqual(self.reason(yes, NOVA, IRIS, TASK), "allowed")
        self.assertEqual(self.reason(yes, IRIS, NOVA, REPLY), "allowed")
        self.assertEqual(Policy(yes).waiting(), [])
        # Only asked for: not a yes.
        asked = org(rules=allow, reach=reach, confirmed=confirmed(organisation, NOVA, IRIS, at=""))
        self.assertEqual(self.reason(asked, NOVA, IRIS, TASK), "confirm")

    def test_step_4_comes_after_2_and_3(self):
        reach = {NOVA: Reach(internet=True)}
        self.assertEqual(self.reason(org(reach=reach), NOVA, IRIS, NOTE), "not_allowed")
        denied = org(rules=[rule(ALLOW, NOVA, IRIS, [NOTE], 1), rule(DENY, NOVA, IRIS, [NOTE], 2)], reach=reach)
        self.assertEqual(self.reason(denied, NOVA, IRIS, NOTE), "denied")
        self.assertEqual(Policy(denied).waiting(), [])          # nothing to confirm: it stays closed anyway

    def test_unknown_values_are_never_a_yes(self):
        organisation = org(rules=[rule(ALLOW, NOVA, IRIS, SENDABLE)])
        self.assertEqual(self.reason(organisation, NOVA, IRIS, "broadcast"), "unknown")
        self.assertEqual(self.reason(organisation, NOVA, 99, NOTE), "unknown")
        self.assertEqual(self.reason(organisation, 99, IRIS, NOTE), "unknown")
        self.assertEqual(self.reason(organisation, NOVA, NOVA, NOTE), "same_program")

    def test_an_answer_cannot_be_mistaken_for_a_yes(self):
        rules = Policy(org(rules=[rule(ALLOW, NOVA, IRIS, [NOTE])]))
        self.assertTrue(rules.decide(NOVA, IRIS, NOTE, ()))
        self.assertFalse(rules.decide(IRIS, NOVA, NOTE, ()))            # an object, but not a true one
        with self.assertRaises(TypeError):
            rules.decide(NOVA, IRIS, NOTE)                              # whose text it carries must be said


class PassingOnTests(Case):
    """Step 5: Nova writes to Iris and may carry text from Atlas."""
    allow = [rule(ALLOW, NOVA, IRIS, SENDABLE, 1), rule(ALLOW, IRIS, NOVA, SENDABLE, 2)]

    def test_no_rule_between_the_two_is_fine(self):
        self.assertEqual(set(self.reasons(org(rules=self.allow), NOVA, IRIS, [ATLAS]).values()), {"allowed"})

    def test_a_cut_follows_the_text(self):
        organisation = org(rules=[*self.allow, rule(DENY, ATLAS, IRIS, KINDS, 3)])
        self.assertEqual(set(self.reasons(organisation, NOVA, IRIS, [ATLAS]).values()), {"passed_on"})
        self.assertEqual(Policy(organisation).decide(NOVA, IRIS, NOTE, [SCOUT, ATLAS]).origin_id, ATLAS)
        self.assertEqual(set(self.reasons(organisation, NOVA, IRIS, [SCOUT]).values()), {"allowed"})
        self.assertEqual(set(self.reasons(organisation, NOVA, IRIS).values()), {"allowed"})

    def test_the_other_direction_does_not_count(self):
        organisation = org(rules=[*self.allow, rule(DENY, IRIS, ATLAS, KINDS, 3)])
        self.assertEqual(self.reason(organisation, NOVA, IRIS, NOTE, [ATLAS]), "allowed")

    def test_a_forbidden_note_does_not_travel_on_as_a_question(self):
        organisation = org(rules=[*self.allow, rule(DENY, ATLAS, IRIS, [NOTE], 3)])
        self.assertEqual(set(self.reasons(organisation, NOVA, IRIS, [ATLAS]).values()), {"passed_on"})

    def test_what_the_third_program_may_send_itself_may_be_passed_on(self):
        organisation = org(rules=[*self.allow, rule(ALLOW, ATLAS, IRIS, [NOTE], 3), rule(DENY, ATLAS, IRIS, [TASK], 4)])
        self.assertEqual(self.reasons(organisation, NOVA, IRIS, [ATLAS]),
                         {NOTE: "allowed", QUESTION: "passed_on", TASK: "passed_on", REPLY: "allowed"})    # a reply is a note here

    def test_an_unconfirmed_difference_in_reach_follows_the_text(self):
        reach = {ATLAS: Reach(internet=True)}
        organisation = org(rules=self.allow, reach=reach)
        self.assertEqual(self.reason(organisation, NOVA, IRIS, NOTE, [ATLAS]), "passed_on")
        yes = org(rules=self.allow, reach=reach, confirmed=confirmed(organisation, ATLAS, IRIS))
        self.assertEqual(self.reason(yes, NOVA, IRIS, NOTE, [ATLAS]), "allowed")
        # A rule that would let Atlas write there itself does not replace the confirmation.
        direct = org(rules=[*self.allow, rule(ALLOW, ATLAS, IRIS, SENDABLE, 3)], reach=reach)
        self.assertEqual(self.reason(direct, NOVA, IRIS, NOTE, [ATLAS]), "passed_on")

    def test_own_text_comes_and_goes(self):
        organisation = org(rules=[*self.allow, rule(DENY, IRIS, SCOUT, KINDS, 3)])
        self.assertEqual(self.reason(organisation, NOVA, IRIS, NOTE, [IRIS, NOVA]), "allowed")

    def test_text_of_nobody_known_is_not_passed_on(self):
        self.assertEqual(self.reason(org(rules=self.allow), NOVA, IRIS, NOTE, [99]), "passed_on")

    def test_it_is_checked_in_a_preview_too(self):
        organisation = org(rules=[*self.allow, rule(DENY, ATLAS, IRIS, KINDS, 3)], enabled=False)
        self.assertEqual(self.reason(organisation, NOVA, IRIS, NOTE, [ATLAS], preview=True), "passed_on")


class UnitTests(Case):
    def test_a_unit_in_a_rule_is_its_manager_and_direct_members(self):
        units = [Unit(1, "Marketing", manager_id=NOVA, members=(IRIS,), template="none"),
                 Unit(2, "Social", parent_id=1, members=(SCOUT,), template="none")]
        organisation = org(units=units, rules=[rule(ALLOW, (UNIT, 1), ATLAS, [NOTE], 5)])
        self.assertEqual(Policy(organisation).links(), {(NOVA, ATLAS): (NOTE,), (IRIS, ATLAS): (NOTE,)})
        back = org(units=units, rules=[rule(ALLOW, ATLAS, (UNIT, 1), [TASK], 5)])
        self.assertEqual(Policy(back).links(), {(ATLAS, NOVA): (TASK,), (ATLAS, IRIS): (TASK,)})

    def test_a_rule_within_one_unit(self):
        units = [Unit(1, "Marketing", manager_id=NOVA, members=(IRIS, SCOUT))]
        organisation = org(units=units, rules=[rule(DENY, (UNIT, 1), (UNIT, 1))])
        self.assertEqual(Policy(organisation).links(), {})

    def links(self, template):
        """Nova manages Iris and Atlas; Scout manages the unit below."""
        return Policy(org(units=[Unit(1, "Coding", manager_id=NOVA, members=(IRIS, ATLAS), template=template),
                                 Unit(2, "Tests", parent_id=1, manager_id=SCOUT, template="none")])).links()

    def test_template_managers_and_peers(self):
        down, up = (NOTE, QUESTION, TASK), (NOTE, QUESTION)
        self.assertEqual(self.links("managers_peers"), {
            (NOVA, IRIS): down, (NOVA, ATLAS): down, (NOVA, SCOUT): down,
            (IRIS, NOVA): up, (ATLAS, NOVA): up, (SCOUT, NOVA): up,
            (IRIS, ATLAS): up, (ATLAS, IRIS): up})              # Scout is a report here, not a member

    def test_template_managers_only(self):
        down, up = (NOTE, QUESTION, TASK), (NOTE, QUESTION)
        self.assertEqual(self.links("managers"), {
            (NOVA, IRIS): down, (NOVA, ATLAS): down, (NOVA, SCOUT): down,
            (IRIS, NOVA): up, (ATLAS, NOVA): up, (SCOUT, NOVA): up})

    def test_template_none(self):
        self.assertEqual(self.links("none"), {})
        self.assertEqual(set(TEMPLATES), {"managers_peers", "managers", "none"})

    def test_a_unit_without_a_manager(self):
        organisation = org(units=[Unit(1, "Coding", members=(NOVA, IRIS)), Unit(2, "Tests", parent_id=1, members=(SCOUT,)),
                                  Unit(3, "Top", manager_id=ATLAS, members=())])
        self.assertEqual(set(Policy(organisation).links()), {(NOVA, IRIS), (IRIS, NOVA)})
        # Nobody oversees a unit without a manager; its people do not fall to the manager above.
        above = org(units=[Unit(1, "Top", manager_id=ATLAS), Unit(2, "Tests", parent_id=1, members=(SCOUT,))])
        self.assertEqual(unit_reports(above, above.units[1]), set())
        self.assertEqual(Policy(above).links(), {})

    def test_a_program_in_two_units_has_the_rights_of_both(self):
        organisation = org(units=[Unit(1, "Coding", members=(NOVA, IRIS)), Unit(2, "Sales", manager_id=NOVA, members=(ATLAS,))])
        links = Policy(organisation).links()
        self.assertEqual(set(links), {(NOVA, IRIS), (IRIS, NOVA), (NOVA, ATLAS), (ATLAS, NOVA)})
        answer = Policy(organisation).decide(NOVA, ATLAS, TASK, ())
        self.assertEqual((answer.ok, answer.unit_id, answer.rule_id), (True, 2, None))
        self.assertEqual(Policy(organisation).decide(ATLAS, NOVA, REPLY, ()).unit_id, 2)
        # A cut counts in every unit.
        organisation.rules.append(rule(DENY, NOVA, IRIS))
        self.assertEqual(set(Policy(organisation).links()), {(IRIS, NOVA), (NOVA, ATLAS), (ATLAS, NOVA)})

    def test_a_manager_who_is_also_a_member(self):
        organisation = org(units=[Unit(1, "Coding", manager_id=NOVA, members=(NOVA, IRIS))])
        self.assertEqual(Policy(organisation).links(), {(NOVA, IRIS): (NOTE, QUESTION, TASK), (IRIS, NOVA): (NOTE, QUESTION)})
        self.assertIsNone(manager_loop(organisation))

    def test_links_say_the_same_as_decide(self):
        organisation = org(
            units=[Unit(1, "Coding", manager_id=NOVA, members=(IRIS, ATLAS)), Unit(2, "Sales", members=(ATLAS, SCOUT))],
            rules=[rule(ALLOW, (UNIT, 2), NOVA, [TASK], 1), rule(DENY, ATLAS, (UNIT, 1), [QUESTION], 2)],
            reach={SCOUT: Reach(sudo=True)}, enabled=False)
        rules = Policy(organisation)
        links = rules.links()
        for sender in NAMES:
            for receiver in NAMES:
                found = tuple(k for k in SENDABLE if rules.decide(sender, receiver, k, (), preview=True))
                self.assertEqual(links.get((sender, receiver), ()), found, (sender, receiver))
        self.assertEqual(rules.waiting(), [(NOVA, SCOUT), (ATLAS, SCOUT)])


class StructureTests(Case):
    def test_levels_and_unit_loops(self):
        chain = [Unit(i, "U%d" % i, parent_id=i - 1 or None) for i in range(1, 7)]
        organisation = org(units=chain)
        self.assertEqual([unit_level(organisation, u) for u in chain], [1, 2, 3, 4, 5, 6])
        self.assertIsNone(unit_loop(organisation))
        for loop in ([Unit(1, "A", parent_id=1)], [Unit(1, "A", parent_id=2), Unit(2, "B", parent_id=1)],
                     [Unit(1, "A", parent_id=2), Unit(2, "B", parent_id=3), Unit(3, "C", parent_id=1)]):
            self.assertIsNotNone(unit_loop(org(units=loop)))

    def test_manager_loops(self):
        fine = org(units=[Unit(1, "A", manager_id=NOVA, members=(IRIS, ATLAS)), Unit(2, "B", manager_id=IRIS, members=(ATLAS,)),
                          Unit(3, "C", parent_id=1, manager_id=NOVA)])
        self.assertIsNone(manager_loop(fine))
        direct = org(units=[Unit(1, "A", manager_id=NOVA, members=(IRIS,)), Unit(2, "B", manager_id=IRIS, members=(NOVA,))])
        self.assertEqual(set(manager_loop(direct)), {NOVA, IRIS})
        through = org(units=[Unit(1, "A", manager_id=NOVA, members=(SCOUT, IRIS)), Unit(2, "B", manager_id=IRIS, members=(ATLAS,)),
                             Unit(3, "C", manager_id=ATLAS, members=(NOVA,))])
        self.assertEqual(set(manager_loop(through)), {NOVA, IRIS, ATLAS})
        below = org(units=[Unit(1, "A", manager_id=NOVA), Unit(2, "B", parent_id=1, manager_id=IRIS, members=(NOVA,))])
        self.assertEqual(set(manager_loop(below)), {NOVA, IRIS})
        # The circle does not include the manager the search starts with.
        beside = org(units=[Unit(1, "A", manager_id=NOVA, members=(IRIS,)), Unit(2, "B", manager_id=IRIS, members=(ATLAS,)),
                            Unit(3, "C", manager_id=ATLAS, members=(IRIS,))])
        self.assertEqual(set(manager_loop(beside)), {IRIS, ATLAS})

    def test_many_ways_down_to_the_same_program(self):
        """Every manager oversees both of the next layer: 2^31 ways down, which must not be walked one by one."""
        programs = {n: Program(n) for n in range(1, 65)}
        units = {n: Unit(n, manager_id=n, members=tuple(m for m in programs if (m - 1) // 2 == (n - 1) // 2 + 1)) for n in range(1, 63)}
        self.assertIsNone(manager_loop(Org(programs, units)))


class ReachTests(Case):
    def test_each_part_counts(self):
        base = Reach(internet=True, sudo=False, local_network=("192.168.1.2",), mcp=("https://a.example/mcp",),
                     approval="ask", provider=("openai", "https://api.example/v1"))
        for what, other in (("internet", False), ("sudo", True), ("local_network", ()), ("mcp", ("https://b.example/mcp",)),
                            ("approval", "auto"), ("provider", ("anthropic", "https://api.example/v1")),
                            ("provider", ("openai", "http://127.0.0.1:11434/v1"))):
            changed = Reach(**{**base.__dict__, what: other})
            self.assertEqual([d["what"] for d in differences(base, changed)], [what])
            reach = {NOVA: base, IRIS: changed}
            allow = [rule(ALLOW, NOVA, IRIS, [NOTE])]
            organisation = org(rules=allow, reach=reach)
            self.assertEqual(self.reason(organisation, NOVA, IRIS, NOTE), "confirm", what)
            yes = confirmed(organisation, NOVA, IRIS)
            self.assertEqual(self.reason(org(rules=allow, reach=reach, confirmed=yes), NOVA, IRIS, NOTE), "allowed")
            # It lapses when either one changes and they still differ ...
            later = {NOVA: base, IRIS: Reach(**{**changed.__dict__, "local_network": ("10.0.0.9",)})}
            self.assertEqual(self.reason(org(rules=allow, reach=later, confirmed=yes), NOVA, IRIS, NOTE), "confirm", what)
            # ... and is not needed while they are the same.
            same = {NOVA: base, IRIS: base}
            self.assertEqual(self.reason(org(rules=allow, reach=same, confirmed=yes), NOVA, IRIS, NOTE), "allowed")
        self.assertEqual(differences(base, base), [])

    def test_a_fingerprint_belongs_to_two_programs_not_to_two_ids(self):
        one, two = Program(1, "nova", "Nova", "T1"), Program(2, "iris", "Iris", "T2", Reach(sudo=True))
        self.assertEqual(fingerprint(one, two), fingerprint(two, one))
        self.assertEqual(fingerprint(one, two), fingerprint(Program(1, "nova", "Renamed", "T1"), two))
        for other in (Program(1, "atlas", "Nova", "T1"), Program(1, "nova", "Nova", "T9"), Program(3, "nova", "Nova", "T1")):
            self.assertNotEqual(fingerprint(one, two), fingerprint(other, two))
        # Bytes where text belongs (a damaged database) are different values too, not an error.
        bytes_1, bytes_2 = (Program(1, "nova", "Nova", raw) for raw in (b"\x01", b"\x02"))
        self.assertEqual(len({fingerprint(one, two), fingerprint(bytes_1, two), fingerprint(bytes_2, two)}), 3)

    def test_tools_that_act_are_the_ones_that_ask(self):
        """teams.acts() must follow the approval check of the runtime, also for tools added later."""
        ask = {"approval_mode": "ask", "allowed_tools": "[]"}
        for name in [*TOOL_NAMES, *runtime.SERVER_TOOL_NAMES, "mcp__files__write", "no_such_tool"]:
            asks = runtime.needs_approval(ask, name, {"action": "close"})
            self.assertEqual(teams.acts(name), asks, name)
        self.assertFalse(teams.acts("team_send"))
        self.assertFalse(teams.acts("team_reply"))


if __name__ == "__main__":
    unittest.main()
