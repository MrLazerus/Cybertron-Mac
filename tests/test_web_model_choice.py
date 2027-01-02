"""Tests for the "Model override" choice and "Test this program's model" in the web UI:
web/js/model-choice.js, and how forms.js, wizard.js and views/programsettings.js use it.

Like test_web_providers.py the behaviour part runs the real ES module under Node (>= 22) when it
is on the dev machine and is skipped otherwise; the source checks always run.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const m = await import(pathToFileURL(`${web}/js/model-choice.js`).href);
const { MODEL_UNSET } = await import(pathToFileURL(`${web}/js/provider-presets.js`).href);
const results = {};
function check(name, cond, detail = '') {
  results[name] = cond ? true : `FAILED ${detail}`;
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

// --- names -------------------------------------------------------------------------------
check('latest', m.sameModel('x', 'x:latest') && m.sameModel(' x ', 'x') && !m.sameModel('x', 'x:7b') && !m.sameModel('', 'latest'));
check('port_is_no_tag', m.canonicalModel('host:5000/x') === 'host:5000/x:latest' && m.canonicalModel('a/b:c') === 'a/b:c');
check('find', m.findModel(['a:latest', 'b'], 'a') === 'a:latest' && m.findModel(['a:latest', 'a'], 'a') === 'a'
  && m.findModel(['a'], 'test') === '');

// --- what is shown -----------------------------------------------------------------------
const P = { 1: { id: 1, name: 'Local', model: 'qwen:27b' }, 2: { id: 2, name: 'Cloud', model: 'big' }, 3: { id: 3, name: 'New', model: MODEL_UNSET } };
const show = (over = {}) => m.modelView({ provider: P[1], models: ['qwen:27b', 'small:latest'], loading: false, value: '', other: false, ...over });
{
  const v = show();
  check('list_order', same(v.options.map((o) => o[1]), ["Provider's model (qwen:27b)", 'qwen:27b', 'small:latest', 'Other…']), JSON.stringify(v));
  check('default_is_inherit', v.selected === '' && v.list && !v.text && !v.warning);
  check('listed', show({ value: 'small' }).selected === 'model:small:latest' && !show({ value: 'small' }).warning);
  const u = show({ value: 'test' });
  check('unlisted', u.text && u.selected === 'other' && u.warning.includes('"Local"') && u.warning.includes('"test"')
    && u.inherit.includes('qwen:27b'), JSON.stringify(u));
  const none = show({ models: [], value: 'test' });
  check('no_list_text_box', !none.list && none.text && !none.warning && /cannot be checked/.test(none.hint) && none.placeholder.includes('qwen:27b'));
  const wait = show({ models: [], loading: true, value: 'test' });
  check('loading_keeps_value', wait.list && !wait.text && wait.selected === 'model:test' && !wait.warning
    && wait.options.some((o) => o[0] === 'model:test'), JSON.stringify(wait));
  check('no_model_yet', show({ provider: P[3] }).options[0][1] === "Provider's model (none chosen yet)"
    && !show({ provider: P[3], value: 'test' }).inherit.includes(MODEL_UNSET));
  check('no_provider', show({ provider: null, models: [] }).text && !show({ provider: null, models: [] }).list);
  check('model_called_other', m.modelView({ provider: P[1], models: ['other'], loading: false, value: 'other', other: false }).selected === 'model:other');
}

// --- the control ------------------------------------------------------------------------
const calls = [];
const make = (value = '') => m.createModelChoice({ value, getProvider: (id) => P[id] || null,
  loadModels: (id) => new Promise((resolve, reject) => calls.push({ id, resolve, reject })) });
{
  const c = make();
  const first = c.setProvider(1);
  const second = c.setProvider(2);
  calls[1].resolve(['big']);
  await second;
  calls[0].resolve(['qwen:27b']);
  await first;
  check('stale_answer_ignored', same(c.view().options.map((o) => o[1]), ["Provider's model (big)", 'big', 'Other…']), JSON.stringify(c.view()));
}
{
  const c = make();
  calls.length = 0;
  const p = c.setProvider(1);
  c.type('tes');
  calls[0].resolve(['qwen:27b']);
  await p;
  check('answer_keeps_typed_text', c.value === 'tes' && c.view().text && Boolean(c.view().warning));
  c.type('qwen:27b');
  check('typing_a_listed_name_keeps_the_box', c.view().text && !c.view().warning);
  const again = c.setProvider(1);              // a refresh event
  check('refresh_keeps_list_and_text', c.value === 'qwen:27b' && c.view().text && c.view().options.length === 3);
  calls[1].reject(new Error('offline'));
  await again;
  check('failed_refresh_keeps_list', c.view().options.length === 3);
  const moved = c.setProvider(2);
  check('old_list_is_gone', !c.view().options.some((o) => o[1] === 'small:latest') && !c.view().warning);
  calls[2].resolve(['big']);
  await moved;
  check('new_provider_lacks_it', c.value === 'qwen:27b' && c.view().warning.includes('"Cloud"') && c.needsConfirm());
  c.accept();
  check('confirm_once', !c.needsConfirm() && Boolean(c.view().warning));
  c.type('other-name');
  check('confirm_again_for_another_name', c.needsConfirm());
  c.pick('');
  check('use_provider_model', c.value === null && c.view().selected === '' && !c.view().warning && !c.needsConfirm());
  c.pick(m.OTHER);
  check('other_opens_the_box', c.view().text && c.view().selected === 'other' && c.value === null);
  c.pick('model:big');
  check('pick', c.value === 'big' && !c.view().text);
  c.pick(m.OTHER);
  check('other_starts_from_the_choice', c.value === 'big' && c.view().text);
}
{
  const c = make('test');
  calls.length = 0;
  c.store(1, 'test');
  const p = c.setProvider(1);
  let settled = false;
  const wait = c.settled(10000).then(() => { settled = true; });
  await new Promise((r) => setTimeout(r, 5));
  check('settled_waits', settled === false);
  calls[0].resolve(['qwen:27b']);
  await p;
  await wait;
  check('settled_when_loaded', settled);
  check('stored_name_warns_without_a_question', Boolean(c.view().warning) && !c.needsConfirm());
  c.setProvider(1);
  const t0 = Date.now();
  await c.settled(30);
  check('settled_has_a_limit', Date.now() - t0 < 5000);
  await c.setProvider(null);
  check('no_provider_any_more', !c.view().list && c.value === 'test' && !c.view().warning);
  await c.settled(10000);
}

// --- the test result --------------------------------------------------------------------
{
  const res = (over) => m.modelTestView({ ok: true, tools_ok: true, detail: 'pong', latency_ms: 12, provider_id: 1, provider_name: 'Local', model: 'qwen', override: false, ...over });
  const good = res();
  check('test_pass', good.cls === 'is-ok' && same(good.checks.map((c) => c[1]), ['PASS', 'PASS']) && good.about.includes('Local') && good.detail === 'pong');
  const tools = res({ tools_ok: false });
  check('test_no_tools', tools.cls === 'is-warn' && same(tools.checks.map((c) => c[1]), ['PASS', 'FAIL']) && Boolean(tools.hint));
  const bad = res({ ok: false, tools_ok: false, override: true, model: 'test', detail: 'no such model' });
  check('test_fail', bad.cls === 'is-error' && same(bad.checks.map((c) => c[1]), ['FAIL', 'FAIL']) && /override/.test(bad.about)
    && bad.detail === 'no such model' && !bad.hint);
  check('test_no_provider', res({ ok: false, provider_id: null, provider_name: '', model: '' }).about === '' && m.modelTestView(null).cls === 'is-error');
}

console.log(JSON.stringify(results));
process.exit(0);
"""


def _node() -> str | None:
    exe = shutil.which("node")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
        return exe if int(out.lstrip("v").split(".")[0]) >= 22 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class ModelChoiceTests(unittest.TestCase):
    def test_behaviour(self):
        node = _node()
        if node is None:
            self.skipTest("Node.js >= 22 is not installed on this machine")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertGreater(len(results), 30)
        for name, value in results.items():
            with self.subTest(name):
                self.assertIs(value, True, value)


class ModelChoiceSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        js = WEB / "js"
        cls.choice = (js / "model-choice.js").read_text(encoding="utf-8")
        cls.forms = (js / "forms.js").read_text(encoding="utf-8")
        cls.wizard = (js / "wizard.js").read_text(encoding="utf-8")
        cls.settings = (js / "views" / "programsettings.js").read_text(encoding="utf-8")

    def test_the_logic_needs_no_dom(self):
        self.assertIsNone(re.search(r"\b(document|window)\.", self.choice))

    def test_controls_are_labelled_and_described(self):
        self.assertIn("label.htmlFor = view.list ? select.id : input.id;", self.forms)
        self.assertIn("input.setAttribute('aria-label', 'Name of the other model')", self.forms)
        self.assertIn("control.setAttribute('aria-describedby', `${hint.id} ${warning.id}`)", self.forms)
        self.assertRegex(self.forms, r"class: 'model-warning'[^\n]*role: 'status'")

    def test_both_forms_ask_before_saving_an_unlisted_name(self):
        self.assertIn("await model.confirm(nextBtn, () => active === modal)", self.wizard)
        submit = self.settings[self.settings.index("form.addEventListener('submit'"):]
        self.assertLess(submit.index("await model.confirm(saveBtn, "), submit.index("api.put("))

    def test_save_reads_the_fields_after_the_wait_and_stops_when_left(self):
        save = self.settings[self.settings.index("async function save()"):].split("api.put(", 1)[0]
        before, after = save.split("await model.confirm(saveBtn, () => !gone);", 1)
        self.assertNotIn(".value", before)
        self.assertEqual(re.findall(r"\bawait\b", after), ["await"])       # only the PUT itself
        self.assertLess(after.index("if (gone) return;"), after.index("maxSteps.value"))
        self.assertIn("const edits = editCount;", after)
        self.assertIn("gone = true;", self.settings[self.settings.index("destroy() {"):])
        self.assertIn("if (saving) return;", self.settings)
        confirm = self.forms[self.forms.index("async confirm(btn, isOpen"):]
        self.assertLess(confirm.index("if (!isOpen()) return false;"), confirm.index("confirmDialog("))

    def test_a_changed_provider_clears_the_test_result(self):
        handler = self.settings[self.settings.index("subs.on('providers', () => {"):].split("\n  });", 1)[0]
        self.assertIn("if (testedProvider !== usedProvider()) clearTest();", handler)
        self.assertIn("testedProvider = usedProvider();", self.settings)

    def test_untouched_model_fields_are_not_written_back(self):
        # another tab or the local model setup may have changed them while the form was open
        self.assertIn("if (modelEdited) body.model = model.value;", self.settings)
        self.assertIn("if (modelEdited || shownModel === storedModel()) return;", self.settings)

    def test_program_model_test_uses_saved_settings_only(self):
        self.assertIn("api.post(`/api/programs/${id}/model-test`)", self.settings)
        self.assertIn("testBtn.disabled = dirty || testing > 0;", self.settings)
        self.assertIn("Save your changes first", self.settings)
        self.assertIn("if (mine !== testing) return;", self.settings)


if __name__ == "__main__":
    unittest.main()
