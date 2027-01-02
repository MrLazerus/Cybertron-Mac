"""The ready-made teams in the web UI without a browser (web/js/templates-model.js, the store and the gallery's files).

Like test_web_teams.py this runs the real ES modules under Node when a recent Node (>= 22) is on the dev
machine, and skips that part otherwise. Nothing here is needed on the VM.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER
import make_templates
from cybertron import team_library, team_templates

WEB = Path(__file__).resolve().parent.parent / "web"
VIEWS = WEB / "js" / "views"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);
globalThis.window = globalThis;
const t = await mod('templates-model.js');
const store = await mod('store.js');
const results = {};
const same = (name, got, want) => {
  const [a, b] = [JSON.stringify(got), JSON.stringify(want)];
  results[name] = a === b ? true : `FAILED got ${a}, want ${b}`;
};
const ids = (list) => list.map((x) => x.id);
const role = (id, title, summary, variants, more = {}) => ({ id, title, summary, variants, lead: false, checker: false, optional: false, checks_in_small: false, ...more });
const both = ['small', 'large'];
const sales = { id: 'sales', name: 'Sales', description: 'Finds customers.', group: 'growth', icon: 'search', roles: [
  role('lead', 'Sales Lead', 'Plans the work.', both, { lead: true, checks_in_small: true }),
  role('writer', 'Writer', 'Drafts letters.', both),
  role('checker', 'Checker', 'Checks facts.', ['large'], { checker: true }),
  role('pictures', 'Illustrator', 'Makes pictures.', ['large'], { optional: true }),
] };
const legal = { id: 'legal', name: 'Legal', description: 'Reads contracts.', group: 'business', counts: { small: 3, large: 6 }, roles: [
  role('reader', 'Reader', 'Reads letters.', both, { lead: true })] };

// --- teams and roles ---------------------------------------------------------------------
same('icon', [t.teamIcon(sales, () => true), t.teamIcon({ id: 'new', icon: 'bolt' }, () => true), t.teamIcon({ id: 'new', icon: 'odd' }, () => false), t.teamIcon({ id: 'new' }, () => true)],
  ['target', 'bolt', 'team', 'team']);
same('roles', [ids(t.rolesOf(sales, 'small')), ids(t.rolesOf(sales, 'large')), ids(t.rolesOf(sales, 'large', ['pictures'])), ids(t.rolesOf(sales, 'small', ['pictures']))],
  [['lead', 'writer'], ['lead', 'writer', 'checker'], ['lead', 'writer', 'checker', 'pictures'], ['lead', 'writer']]);
same('optional_roles', [ids(t.optionalRoles(sales, 'small')), ids(t.optionalRoles(sales, 'large'))], [[], ['pictures']]);
same('counts', [t.countText(sales, 'small'), t.countText(sales, 'large'), t.countText(legal, 'large')], ['2 programs', '3 programs, 1 optional', '6 programs']);
same('badges', [t.roleBadges(sales.roles[0], 'small'), t.roleBadges(sales.roles[0], 'large'), t.roleBadges(sales.roles[2], 'large'), t.roleBadges(sales.roles[3], 'large')],
  [['Lead', 'Checker'], ['Lead'], ['Checker'], ['Optional']]);

// --- search ------------------------------------------------------------------------------
const find = (query) => t.searchTeams([sales, legal], query).map((f) => [f.team.id, f.role]);
same('search_nothing_typed', find('  '), [['sales', ''], ['legal', '']]);
same('search_name_any_case', find('SALES'), [['sales', '']]);
same('search_names_the_role', find('letters'), [['sales', 'Writer'], ['legal', 'Reader']]);
same('search_every_word', [find('sales letters'), find('sales contracts')], [[['sales', 'Writer']], []]);
const groups = [{ id: 'growth', label: 'Growth' }, { id: 'empty', label: 'Empty' }, { id: 'business', label: 'Business' }];
same('groups', t.groupTeams(groups, t.searchTeams([legal, sales], '')).map((g) => [g.label, g.items.map((i) => i.team.id)]), [['Growth', ['sales']], ['Business', ['legal']]]);
same('found_text', [t.foundText(0), t.foundText(1), t.foundText(2)], ['No team found', '1 team found in all groups', '2 teams found in all groups']);

// --- models and places -------------------------------------------------------------------
same('fit_words', ['good', 'warn', 'none', 'later'].map((l) => t.fitView(l).text), ['Fits', 'Check models', 'No model', 'Not checked']);
const one = { provider_id: 1, model: 'a' };
const two = { provider_id: 2, model: 'b' };
same('resources', t.resourcesBody(one, new Map([['writer', two], ['gone', two]]), ['lead', 'writer']), { default: one, roles: { writer: two } });
const fit = (level, free, ok = true) => ({ level, summary: `about ${level}`, programs: { needed: 3, free, ok } });
const view = (...args) => { const v = t.createView(...args); return [v.disabled, v.label, v.tone]; };
same('create_good', t.createView(fit('good', 9)), { disabled: false, label: 'Create team', tone: 'good', text: 'about good' });
same('create_warning_never_stops', [view(fit('warn', 9)), view(fit('none', 9))], [[false, 'Create team anyway', 'warn'], [false, 'Create team anyway', 'warn']]);
same('create_full_grid_stops', [view(fit('good', 2, false)), view(fit('warn', 0, false))], [[true, 'Create team', 'bad'], [true, 'Create team', 'bad']]);
same('create_full_grid_words', [2, 1, 0].map((n) => t.createView(fit('good', n, false)).text.split('. ')[0]), [
  'This team needs 3 places, but only 2 are free in the grid', 'This team needs 3 places, but only 1 is free in the grid', 'This team needs 3 places, but none are free in the grid']);
same('create_not_checked', [view(null), view(null, 'no connection'), t.createView(null, 'no connection').text], [[false, 'Create team', ''], [false, 'Create team', ''], 'The models could not be checked: no connection']);
same('places_text', [t.placesText(null), t.placesText({ needed: 3, free: 9 }), t.placesText({ needed: 1, free: 1 })], ['', 'Uses 3 of 9 free places in the grid.', 'Uses 1 of 1 free place in the grid.']);
const units = [{ id: 1, parent_id: null, position: 1, name: 'Growth' }, { id: 2, parent_id: 1, position: 1, name: 'EMEA' }];
same('place_options', t.placeOptions(units, 'Growth'), [['group', 'In the unit "Growth"'], ['', 'At the top, in no other unit'], ['1', 'Below Growth'], ['2', 'Below Growth / EMEA']]);
same('place_unit_is_made', [t.placeOptions([], 'Growth')[0][1], t.placeOptions(units, 'EMEA')[0][1]], ['In the unit "Growth" (is made)', 'In the unit "EMEA" (is made)']);
same('place_sent', ['group', '', '7'].map(t.placeOf), ['group', null, 7]);

// --- signature ---------------------------------------------------------------------------
same('signature', [{ state: 'signed', text: 'Signed.', fingerprint: 'ab' }, { state: 'bad' }, { state: 'later' }, null].map(t.signatureView).map((s) => [s.cls, s.text, s.fingerprint]), [
  ['is-good', 'Signed.', 'ab'], ['is-bad', 'The signature is not valid.', ''], ['is-warn', 'Nothing is known about the signature.', ''], ['is-warn', 'Nothing is known about the signature.', '']]);

// --- instruction texts -------------------------------------------------------------------
const files = [{ path: 'c', kind: 'common', title: 'House rules' }, { path: 'w', kind: 'role', role: 'writer', title: 'x' },
  { path: 'l', kind: 'role', role: 'lead', title: 'x' }, { path: 'r', kind: 'team', title: 'Team rules' }];
same('files', t.fileSections(files, sales, 'small').map((s) => [s.id, s.items.map((i) => [i.path, i.title, i.badges])]), [
  ['roles', [['l', 'Sales Lead', ['Lead', 'Checker']], ['w', 'Writer', []]]], ['rules', [['c', 'House rules', []], ['r', 'Team rules', []]]]]);
same('files_none', t.fileSections([], sales, 'small'), []);
const text = (data) => t.textState({ content: 'mine', default: 'standard', ...data });
const flags = (s) => [s.edited, s.missing, s.newer, s.differs];
same('text_library', [flags(text({ edited: false })), flags(text({ edited: true })), flags(text({ edited: true, default_changed: true }))],
  [[false, false, false, false], [true, false, false, true], [true, false, true, true]]);
same('text_program', [flags(text({ state: 'default' })), flags(text({ state: 'edited' })), flags(text({ state: 'missing' }))], [[false, false, false, false], [true, false, false, true], [false, true, false, true]]);
same('text_without_default', [text({ state: 'edited', default: null }).differs, t.textState({ state: 'missing' }).standard], [false, null]);
same('notice', [text({}), text({ edited: true }), text({ default_changed: true }), text({ edited: true, default_changed: true }), text({ state: 'missing' }), text({ state: 'missing', default: null })]
  .map((s) => t.textNotice(s).slice(0, 31)), ['', '', 'A newer default is available. "', 'A newer default is available. Y', 'This file is gone from the prog', 'This file is gone from the prog']);
same('problem', [t.textProblem(' \n'), t.textProblem('ok'), t.textProblem('x'.repeat(40000)), t.textProblem('x'.repeat(40001))],
  ['The text is empty. Use "Reset to default" to get the original back.', '', '', 'The text is too long: 40,001 of at most 40,000 characters.']);

// --- making a team -----------------------------------------------------------------------
const step = (done, current, total = 4) => Object.values(t.progressView({ done, total, current }));
same('progress', [step(0, ''), step(1, 'Nova'), step(4, ''), step(4, 'Putting the team together'), step(2, 'Removing what was made'), step(9, '', 4), step(0, '', 0)], [
  [0, 'Starting', '0 of 4 programs'], [25, 'Making Nova', '1 of 4 programs'], [100, 'Putting the team together', '4 of 4 programs'], [100, 'Putting the team together', '4 of 4 programs'],
  [50, 'Removing what was made', '2 of 4 programs'], [100, 'Putting the team together', '4 of 4 programs'], [0, 'Starting', '0 of 1 program']]);
const team = { unit_id: 5, program_ids: [11, 12, 13] };
const programs = { 11: {}, 12: { template: { lead: true } } };
same('lead', [t.leadOf(team, [{ id: 5, manager_id: 13 }], (id) => programs[id]), t.leadOf(team, [{ id: 5, manager_id: 99 }], (id) => programs[id]), t.leadOf(team, null, () => undefined), t.leadOf({ program_ids: [] }, [], () => null)], [13, 12, 11, null]);
same('links_to_confirm', [t.linksToConfirm(team, { confirmations: { open: [{ program_ids: [11, 12] }, { program_ids: [11, 99] }, { program_ids: [13] }] } }), t.linksToConfirm(team, {}), t.linksToConfirm(team, null)], [2, 0, 0]);

// --- test drive --------------------------------------------------------------------------
same('steps', ['waiting', 'running', 'done', 'failed', 'later'].map((s) => t.stepView(s).text), ['Waiting', 'Working', 'Done', 'Failed', 'Waiting']);
const steps = [{ title: 'Lead', state: 'done' }, { title: 'Writer', state: 'running' }];
same('trial', [null, { state: 'running', steps: [] }, { state: 'running', steps }, { state: 'done', steps }, { state: 'stopped' }, { state: 'failed', detail: 'No answer.' }].map(t.trialLine), [
  '', 'The test drive is starting.', 'Step 2 of 2: Writer is working.', 'The test drive is finished.', 'The test drive was stopped.', 'The test drive failed. No answer.']);

// --- the Code tab --------------------------------------------------------------------------
const hook = { available: true, teams: ['sales'], roles: { sales: ['writer', 'checker'] } };
same('coding_roles', [ids(t.codingRoles(hook, sales, t.rolesOf(sales, 'small'))), ids(t.codingRoles(hook, sales, t.rolesOf(sales, 'large'))), t.codingRoles(hook, legal, legal.roles),
  t.codingRoles({ ...hook, available: false }, sales, sales.roles), t.codingRoles(undefined, sales, sales.roles), t.codingRoles({ available: false, teams: [] }, sales, sales.roles)],
[['writer'], ['writer', 'checker'], [], [], [], []]);
same('name_list', [[], ['A'], ['A', 'B'], ['A', 'B', 'C']].map(t.nameList), ['', 'A', 'A and B', 'A, B and C']);
const called = (id) => `P${id}`;
same('coding_text', [t.codingText({}, called), t.codingText({ coding: [] }, called), t.codingText({ coding: [{ program_id: 1, on: true }, { program_id: 2, on: false }] }, called)], ['', '',
  'Heavy coding is on for P1. You can give them coding tasks in their Code tab. Heavy coding is off for P2. You can change this for each program in its Settings tab.']);

// --- the store ---------------------------------------------------------------------------
{
  const seen = [];
  for (const topic of ['template.team', 'template.trial']) store.on(topic, (data) => seen.push([topic, data]));
  store.applyEvent('template.team', { team: { id: 3, state: 'making' } });
  store.applyEvent('template.team', {});
  store.applyEvent('template.trial', { trial: { state: 'running' } });
  store.applyEvent('template.trial', { trial: null });
  same('store_events', seen, [['template.team', { id: 3, state: 'making' }], ['template.trial', { state: 'running' }], ['template.trial', null]]);
}
console.log(JSON.stringify({ results, max: t.MAX_TEXT, variants: t.VARIANTS.map((v) => v[0]) }));
"""


def _node() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout
    match = re.match(r"v(\d+)", version)
    return node if match and int(match.group(1)) >= 22 else None


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TemplatesModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if not node:
            raise unittest.SkipTest("needs Node >= 22 on the dev machine")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f"harness crashed:\n{proc.stdout}\n{proc.stderr}")
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_every_check_passed(self):
        self.assertGreaterEqual(len(self.out["results"]), 35)
        self.assertEqual({k: v for k, v in self.out["results"].items() if v is not True}, {})

    def test_the_limits_are_those_of_the_server(self):
        self.assertEqual(self.out["max"], team_templates.MAX_EDIT_CHARS)
        self.assertEqual(set(self.out["variants"]), {"small", "large"})


class GalleryFilesTests(unittest.TestCase):
    def test_every_team_has_a_picture(self):
        model = read(WEB / "js" / "templates-model.js")
        block = re.search(r"const TEAM_ICONS = \{\n(.*?)\n\};", model, re.S)[1]
        pictures = {plain or quoted: name for quoted, plain, name in re.findall(r"(?:'([\w-]+)'|\b(\w+)): '(\w+)'", block)}
        teams = {team["id"] for team in make_templates.describe()["teams"]}
        self.assertEqual(set(pictures), teams)
        self.assertEqual(len(set(pictures.values())), len(teams), "two teams with the same picture")
        icons = re.search(r"const ICONS = \{\n(.*?)\n\};", read(WEB / "js" / "dom.js"), re.S)[1]
        self.assertLessEqual(set(pictures.values()), set(re.findall(r"^  '?([\w-]+)'?: \[", icons, re.M)))

    def test_the_fields_stop_where_the_server_stops(self):
        self.assertIn(f"maxLength: {team_templates.TRIAL_REQUEST_CHARS}", read(VIEWS / "teams-gallery-trial.js"))
        self.assertIn(f"maxLength: {min(team_templates.MAX_UNIT_NAME, team_library.MAX_NAME)}", read(VIEWS / "teams-gallery-setup.js"))

    def test_the_words_for_progress_are_those_of_the_server(self):
        """The page tells these from the name of a program by comparing them."""
        server = read(Path(team_templates.__file__))
        for words in ("Putting the team together", "Removing what was made"):
            self.assertIn(f'"{words}"', server)

    def test_the_stylesheet_is_linked(self):
        self.assertIn('href="/css/teams-gallery.css"', read(WEB / "index.html"))

    def test_every_tick_box_has_an_information_button(self):
        """Tick boxes come only from tickRow and infoToggle, and both put the button beside the box."""
        boxes = [p.name for p in sorted(VIEWS.glob("teams-gallery*.js")) + [VIEWS / "teams-instructions.js"]
                 if re.search(r"type: 'checkbox'", read(p))]
        self.assertLessEqual(set(boxes), {"teams-gallery-parts.js"})
        row = read(VIEWS / "teams-gallery-parts.js").split("export function tickRow(")[1].split("\nexport ")[0]
        self.assertIn("infoButton(", row)


if __name__ == "__main__":
    unittest.main()
