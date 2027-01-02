"""The "Shared with" editor in the web UI: audience.js and the resource model (real ES modules
under Node >= 22, skipped otherwise), and static checks of where the control is wired in.

The dialog itself needs a DOM, which Node does not have; it was checked by hand in a browser
against the fake grid. The access rule is the server's (tests/test_audience.py)."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER
from test_web_messages import _node

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);
globalThis.window = globalThis;

const a = await mod('audience.js');
const model = await mod('resource-model.js');
const results = {};
function check(name, cond, detail = '') { results[name] = cond ? true : `FAILED ${detail}`; }

check('label_all', a.audienceLabel(null) === 'All programs' && a.audienceLabel(undefined) === 'All programs');
check('label_none', a.audienceLabel([]) === 'No programs');
check('label_one', a.audienceLabel([4]) === '1 program');
check('label_many', a.audienceLabel([3, 1, 3, 2]) === '3 programs', a.audienceLabel([3, 1, 3, 2]));
check('normalize', JSON.stringify(a.normalizeAudience([3, '1', 3, 0, -2, 1.5, 'x'])) === '[1,3]');
check('normalize_null', a.normalizeAudience(null) === null && a.normalizeAudience('all') === null);
check('same', a.sameAudience([2, 1], [1, 2]) && a.sameAudience(null, undefined) && !a.sameAudience(null, [])
  && !a.sameAudience([1], [1, 2]));
const programs = [{ id: 1, name: 'Ada' }, { id: 2, name: 'Bob' }, { id: 3, name: 'Cy' }];
check('names', a.audienceNames([3, 1], programs) === 'Ada, Cy', a.audienceNames([3, 1], programs));
check('names_all', /including programs created later/.test(a.audienceNames(null, programs)));
check('later_hint', a.LATER_HINT === 'Programs created later receive "All programs" items only.');

// resource model: the audience travels in the list PUT only for a new shared resource
const stored = model.toDraft({ id: 7, name: 'Vault', kind: 'api', audience: [2] });
check('draft_keeps_audience', JSON.stringify(stored.audience) === '[2]');
check('stored_omits_audience', !('audience' in model.toPayload(stored, { shared: true })));
const fresh = model.toDraft({});
fresh.name = 'New';
check('new_all_by_default', model.toPayload(fresh, { shared: true }).audience === null);
fresh.audience = [3, 1];
check('new_sends_choice', JSON.stringify(model.toPayload(fresh, { shared: true }).audience) === '[3,1]');
check('own_list_never_sends', !('audience' in model.toPayload(fresh)));
check('legacy_draft_is_all', model.toDraft({ id: 1, name: 'x' }).audience === null);

// a program deleted while the view was open: its id is dropped, not sent (the server refuses it)
check('live_drops_deleted', JSON.stringify(a.liveAudience([3, 5], programs)) === '[3]', JSON.stringify(a.liveAudience([3, 5], programs)));
check('live_keeps_all', a.liveAudience(null, programs) === null && JSON.stringify(a.liveAudience([], programs)) === '[]');
const staleDraft = model.toDraft({});
staleDraft.name = 'Stale';
staleDraft.audience = [3, 5];
check('payload_drops_deleted', JSON.stringify(model.toPayload(staleDraft, { shared: true, programs: programs }).audience) === '[3]');
staleDraft.audience = [5];
check('payload_only_deleted_is_nobody', JSON.stringify(model.toPayload(staleDraft, { shared: true, programs: programs }).audience) === '[]');

console.log(JSON.stringify(results));
process.exit(0);
"""


def js(name: str) -> str:
    return (WEB / "js" / name).read_text(encoding="utf-8")


class AudienceModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if not node:
            raise unittest.SkipTest("needs Node >= 22 on the dev machine")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS,
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f"harness crashed:\n{proc.stdout}\n{proc.stderr}")
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_every_check_passed(self):
        self.assertGreaterEqual(len(self.results), 16)
        failed = {k: v for k, v in self.results.items() if v is not True}
        self.assertEqual(failed, {})


class WiringTests(unittest.TestCase):
    def test_both_settings_tabs_have_the_control(self):
        brain = js("views/brain.js")
        self.assertIn("sharedOnly && scopeName === 'shared' ? audienceChip(", brain)
        self.assertIn("`/api/brain/shared/${encodeURIComponent(file.name)}/audience`, { audience }", brain)
        resources = js("views/resources.js")
        self.assertIn("isShared ? audienceRow(draft) : null", resources)
        self.assertIn("`/api/resources/shared/${draft.id}/audience`, { audience }", resources)

    def test_dialog_explains_later_programs_and_saves_explicitly(self):
        src = js("audience.js")
        self.assertIn("LATER_HINT", src)
        self.assertIn("button('Save'", src)
        self.assertIn("saveBtn.disabled = sameAudience(next, start)", src)    # nothing to save, no Save
        self.assertIn("avatar(program, 'sm')", src)                              # names with their badges

    def test_dialog_and_list_save_drop_deleted_programs(self):
        src = js("audience.js")
        self.assertIn("const live = liveAudience(start, programs);", src)
        self.assertIn("new Set(live === null ? programs.map((b) => b.id) : live)", src)
        self.assertIn("taken off the list when you save", src)
        self.assertIn("toPayload(d, { shared: isShared, programs })", js("views/resources.js"))

    def test_test_as_program_offers_only_the_audience(self):
        src = js("views/resources.js")
        self.assertIn("const programs = eligiblePrograms(draft);", src)
        self.assertIn("pickTestProgram(target, eligiblePrograms(target))", src)

    def test_no_inline_styles(self):
        self.assertIsNone(re.search(r"\.style\.|style:", js("audience.js")))


if __name__ == "__main__":
    unittest.main()
