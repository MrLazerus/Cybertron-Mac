"""Behaviour tests for the Teams view without a browser (web/js/teams-model.js and the store).

Like test_web_messages.py these run the real ES modules under Node when a recent Node (>= 22) is on the
dev machine, and are skipped otherwise. Nothing here is needed on the VM.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from cybertron import teams

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);
globalThis.window = globalThis;
const t = await mod('teams-model.js');
const store = await mod('store.js');
const results = {};
const same = (name, got, want) => {
  const [a, b] = [JSON.stringify(got), JSON.stringify(want)];
  results[name] = a === b ? true : `FAILED got ${a}, want ${b}`;
};
const NAMES = { 1: 'Nova', 2: 'Orion', 3: 'Atlas' };
const nameOf = (id) => NAMES[id];
const endName = (end) => (end.kind === 'unit' ? `Unit ${end.id}` : NAMES[end.id]);

// --- routes ------------------------------------------------------------------------------
same('route_default', t.parseTeamsRoute([]), { page: 'org', chainId: null });
same('route_unknown', t.parseTeamsRoute(['nothing', '4']), { page: 'org', chainId: null });
same('route_chain', t.parseTeamsRoute(['messages', '12']), { page: 'messages', chainId: 12 });
same('route_bad_chain', ['0', '-1', 'x', '1e3', '9'.repeat(20)].map((id) => t.parseTeamsRoute(['messages', id]).chainId), [null, null, null, null, null]);
same('route_chain_elsewhere', t.parseTeamsRoute(['needs', '12']).chainId, null);
same('route_back_and_forth', t.TEAM_PAGES.map((p) => t.parseTeamsRoute(t.teamsHash({ page: p.id }).split('/').slice(2)).page), t.TEAM_PAGES.map((p) => p.id));
same('hash_chain', t.teamsHash({ page: 'messages', chainId: 7 }), '#/teams/messages/7');

// --- sentences ---------------------------------------------------------------------------
const link = (from, to, ...kinds) => ({ from, to, kinds });
same('links_both_ways', t.linkSentences([link(1, 2, 'note', 'question', 'reply'), link(2, 1, 'note', 'question', 'reply')], nameOf), ['Nova and Orion: notes and questions, both ways']);
same('links_one_way', t.linkSentences([link(1, 2, 'note', 'question', 'task'), link(2, 1, 'note')], nameOf), ['Nova to Orion: notes, questions and tasks', 'Orion to Nova: notes']);
same('link_pairs', t.linkPairs([link(2, 1, 'note'), link(1, 3, 'note'), link(1, 2, 'task')], nameOf).map((p) => [p.key, p.lines.length]), [['1-2', 2], ['1-3', 1]]);
const rule = (effect, from, to, kinds, extra = {}) => ({ effect, from, to, kinds, all_kinds: !kinds, readable: true, ...extra });
const P = (id) => ({ kind: 'program', id });
const U = (id) => ({ kind: 'unit', id });
same('rules', [
  t.ruleSentence(rule('deny', P(1), P(2)), endName), t.ruleSentence(rule('allow', P(1), U(4), ['note', 'task']), endName),
  t.ruleSentence(rule('deny', U(4), U(4), ['note', 'task']), endName), t.ruleSentence(rule('allow', P(1), P(2), null, { readable: false }), endName),
], ['Nova may not send anything to Orion', 'Nova may send notes and tasks to Unit 4', 'Programs in Unit 4 may not send notes or tasks to each other', 'A rule from Nova to Orion that cannot be read']);
same('preview_leaves_out_what_is_empty', t.previewSections({ links: { gained: [link(1, 2, 'note')], lost: [] }, waiting: [] }, nameOf).map((s) => [s.id, s.lines]), [['gained', ['Nova to Orion: notes']]]);
same('differences', t.differenceRows({ differs: [{ what: 'internet', values: [true, false] }, { what: 'mcp', values: [[], ['a', 'b']] }, { what: 'approval', values: ['auto', 'ask'] },
  { what: 'credentials', values: [[{ resource_id: 1, name: 'Mail', variables: ['USER'] }], null] }, { what: 'something_new', values: [1, { odd: 1 }] }] }).map((r) => r.values),
[['yes', 'no'], ['none', 'a, b'], ['acts without asking', 'asks first'], ['Mail (USER)', 'not known'], ['1', '{"odd":1}']]);

// --- chat and approvals ------------------------------------------------------------------
const from = (name, kind) => ({ name, kind });
same('origin', [
  t.originLine(null), t.originLine({ started_by: null, messages: [] }), t.originLine({ started_by: 'message', messages: [from('Nova', 'task')] }),
  t.originLine({ started_by: 'message', messages: [from('Nova', 'task'), from('Nova', 'note'), from('Orion', 'note')] }),
  t.originLine({ started_by: 'answer', messages: [] }), t.originLine({ started_by: null, messages: [from('Nova', 'note')] }),
], ['', '', 'Started by a task from Nova, not by you', 'Started by messages from Nova and Orion, not by you', 'Started by your answer to an escalation', 'Has read messages from Nova']);
same('always', [null, {}, { always: true }, { always: false }].map(t.alwaysOffered), [true, true, true, false]);
same('no_wake_line', t.wakeLine(null), '');
same('wake_line', t.wakeLine({ started_by: 'message', from: [from('Nova', 'question')] }).startsWith('Working on a question from Nova.'), true);
same('hold_unknown', t.holdText('later version').length > 0, true);
same('unit_pause', [t.unitPauseText({}), t.unitPauseText({ paused_by: ['Sales'] }), t.unitPauseText({ paused_by: ['Sales', 'EMEA'], own_paused: true }).includes('stays paused')],
  ['', 'Paused with the unit Sales. Resume it on the Teams page.', true]);

// --- the tree ----------------------------------------------------------------------------
const units = [{ id: 1, parent_id: null, position: 2, name: 'B' }, { id: 2, parent_id: null, position: 1, name: 'A' }, { id: 3, parent_id: 1, position: 1, name: 'C' },
  { id: 4, parent_id: 3, position: 1, name: 'D' }, { id: 5, parent_id: 99, position: 9, name: 'Lost' }];
same('tree_order_and_levels', t.flatTree(t.unitTree(units)).map((n) => [n.unit.name, n.level]), [['A', 1], ['B', 1], ['C', 2], ['D', 3], ['Lost', 1]]);
same('tree_ends_on_a_loop', t.flatTree(t.unitTree([{ id: 1, parent_id: 2, position: 1 }, { id: 2, parent_id: 1, position: 1 }])).length, 0);
same('unit_and_below', [...t.unitAndBelow(units, 1)], [1, 3, 4]);
same('unit_path', [t.unitPath(units, 4), t.unitPath([{ id: 1, parent_id: 1, name: 'Self' }], 1)], ['B / C / D', 'Self']);
same('neighbour', [t.neighbour([1, 2, 3], 2), t.neighbour([1, 2, 3], 3), t.neighbour([1], 1), t.neighbour([], 1)], [3, 2, null, null]);

// --- loading: whoever asks while one is under way gets a later answer ---------------------
{
  const waiting = [];
  const shown = [];
  const reload = t.createLoader(() => new Promise((resolve, reject) => waiting.push({ resolve, reject })), (data) => shown.push(data));
  const first = reload();
  const second = reload();
  const third = reload();
  same('loader_one_at_a_time', waiting.length, 1);
  waiting[0].resolve('old');
  await first;
  await new Promise((r) => setTimeout(r, 0));
  same('loader_asks_once_more', waiting.length, 2);
  waiting[1].resolve('new');
  same('loader_later_answer', [await second, await third, shown], ['new', 'new', ['old', 'new']]);
  const fails = reload();
  const after = reload();
  waiting[2].reject(new Error('no'));
  same('loader_error_reaches_its_caller', await fails.then(() => 'ok', (e) => e.message), 'no');
  await new Promise((r) => setTimeout(r, 0));
  waiting[3].resolve('again');
  same('loader_goes_on_after_an_error', await after, 'again');
}

// --- limits, messages, needs you ---------------------------------------------------------
same('read_limit', ['5', ' 7 ', '0', '21', '2.5', '', '-3', '1e1', 'x'].map((v) => t.readLimit(v, { min: 1, max: 20 })), [5, 7, null, null, null, null, null, null, null]);
same('state_words', [t.messageState('opened', 'task'), t.messageState('opened', 'note'), t.messageState('odd')], ['In progress', 'Read', 'odd']);
same('side', [t.sideOf('unit:3'), t.sideOf('program:12'), t.sideOf(''), t.sideOf('unit:x'), t.sideValue(P(2)), t.sideValue(null)], [U(3), P(12), null, null, 'program:2', '']);
same('duration', [t.duration(0, 5000), t.duration(0, 125000), t.duration(0, 3720000), t.duration(NaN, 1), t.duration(5, 1)], ['5 s', '2 min 5 s', '1 h 2 min', '', '']);
const at = '2027-01-01T00:00:00Z';
same('chain_order_at_the_same_time', t.chainSteps({ messages: [{ id: 7, created_at: at }], escalations: [{ id: 1, created_at: at }],
  runs: [{ id: 2, kind: 'wake', created_at: at }, { id: 1, kind: 'own', started_at: at }] }).map((s) => s.key), ['run-1', 'message-7', 'run-2', 'escalation-1']);
same('chain_can_stop', [
  { state: 'open', messages: [], runs: [] }, { state: 'done', messages: [{ state: 'waiting' }], runs: [] }, { state: 'done', messages: [], runs: [{ kind: 'wake', outcome: null }] },
  { state: 'done', messages: [{ state: 'done' }], runs: [{ kind: 'own', outcome: null }, { kind: 'wake', outcome: 'done' }] }].map(t.chainCanStop), [true, true, true, false]);
const parts = t.needsParts({
  escalations: [{ id: 1, state: 'open' }, { id: 2, state: 'answered' }], held: [{ program_id: 1 }], rules: [{ readable: true }, { readable: false }], activity: { reached: ['runs_per_hour'] },
  confirmations: { open: [{ type: 'reach', lapsed: true }, { type: 'reach', lapsed: false }, { type: 'pass', blocks: true }, { type: 'pass', blocks: false, lapsed: true }] } });
same('needs_parts', Object.fromEntries(Object.entries(parts).map(([k, v]) => [k, v.length])), { open: 1, answered: 1, held: 1, closed: 1, passes: 1, waiting: 2, reached: 1, badRules: 1, unclear: 0 });

// --- the store ---------------------------------------------------------------------------
{
  const seen = [];
  for (const topic of ['teams', 'team.chain', 'team.message']) store.on(topic, (data) => seen.push([topic, data]));
  store.applySnapshot({ programs: [], providers: [], pending_approvals: [] });      // from a server without teams
  same('store_without_teams', store.state.teams, { enabled: false, needs_you: 0 });
  store.applySnapshot({ programs: [], providers: [], pending_approvals: [], teams: { enabled: true, needs_you: 2 } });
  same('store_snapshot', store.state.teams, { enabled: true, needs_you: 2 });
  seen.length = 0;
  store.applyEvent('teams.updated', { revision: 3, enabled: true, needs_you: 5 });
  store.applyEvent('team.chain', { id: 1, state: 'open' });
  store.applyEvent('team.message', { id: 2, chain_id: 1 });
  same('store_events', seen, [['teams', { enabled: true, needs_you: 5 }], ['team.chain', { id: 1, state: 'open' }], ['team.message', { id: 2, chain_id: 1 }]]);
}
same('limit_names', Object.keys(t.LIMIT_LABELS).sort().join() === t.LIMIT_GROUPS.flatMap((g) => g.names).sort().join(), true);
console.log(JSON.stringify({ results, limits: Object.keys(t.LIMIT_LABELS) }));
"""


def _node() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout
    match = re.match(r"v(\d+)", version)
    return node if match and int(match.group(1)) >= 22 else None


class TeamsModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if not node:
            raise unittest.SkipTest("needs Node >= 22 on the dev machine")
        proc = subprocess.run([node, "--input-type=module", "-", str(WEB)], input=HARNESS, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f"harness crashed:\n{proc.stdout}\n{proc.stderr}")
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_every_check_passed(self):
        self.assertGreaterEqual(len(self.out["results"]), 40)
        self.assertEqual({k: v for k, v in self.out["results"].items() if v is not True}, {})

    def test_every_limit_of_the_server_has_words(self):
        self.assertEqual(set(self.out["limits"]), set(teams.LIMITS))


class GalleryTests(unittest.TestCase):
    def test_the_planned_groups_and_teams(self):
        source = (WEB / "js" / "views" / "teams-gallery.js").read_text(encoding="utf-8")
        block = re.search(r"const GROUPS = \[\n(.*?)\n\];", source, re.S)[1]
        groups = {}
        for label, team in re.findall(r"label: '([^']+)'|^    \['([^']+)', '", block, re.M):
            if label:
                groups[label] = []
            else:
                groups[list(groups)[-1]].append(team)
        self.assertEqual(groups, {
            "Product & Engineering": ["Software Engineering", "Data & Analytics", "Research & Insights"],
            "Growth & Customers": ["Marketing", "Content Studio", "Sales", "Customer Support"],
            "Business Operations": ["Finance & Accounting", "Legal & Compliance", "People & HR", "Operations & Projects",
                                    "Procurement & Vendors", "Executive Office"],
            "IT & Infrastructure": ["Platform & DevOps", "Microsoft Infrastructure"],
        })

    def test_one_look_for_the_info_button(self):
        """teams.css is loaded last: a rule for .info-btn alone would change the buttons of Settings > Storage too."""
        css = (WEB / "css" / "teams.css").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^(?:button)?\.info-btn\b.*", css), [])


if __name__ == "__main__":
    unittest.main()
