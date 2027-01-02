"""Tests for Settings → LLM providers in the web UI: the presets and protocol rules
(web/js/provider-presets.js) and how web/js/views/settings.js uses them.

Like test_web_mcp.py the behaviour part runs the real ES module under Node (>= 22) when it is on
the dev machine and is skipped otherwise; the source checks always run.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER

REPO = Path(__file__).resolve().parent.parent
WEB = REPO / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const m = await import(pathToFileURL(`${web}/js/provider-presets.js`).href);
const results = {};
function check(name, cond, detail = '') {
  results[name] = cond ? true : `FAILED ${detail}`;
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const preset = (id) => m.PRESETS.find((p) => p.id === id);
const throws = (fn, text) => {
  try { fn(); } catch (err) { return String(err.message).includes(text); }
  return false;
};
const body = (over = {}) => ({ name: 'P', protocol: 'openai', base_url: 'https://x.example/v1', model: 'm', headers: {},
  extra_body: {}, verify_tls: true, vision: false, context_tokens: 64000, max_output_tokens: 8192, temperature: null,
  is_default: false, ...over });

// --- presets -----------------------------------------------------------------------------
check('groups', same(m.PRESET_GROUPS.map((g) => [g.id, g.label, g.focus, g.presets.map((p) => p.label)]),
  [['cloud', 'Cloud', 'api_key', ['DeepSeek', 'Claude', 'OpenAI']], ['own', 'Your own', 'base_url', ['Corporate', 'Local']]]),
  JSON.stringify(m.PRESET_GROUPS.map((g) => [g.id, g.label, g.focus, g.presets.map((p) => p.label)])));
check('flat_ids', same(m.PRESETS.map((p) => p.id), ['deepseek', 'claude', 'openai', 'corporate', 'local']));
check('flat_focus', same(m.PRESETS.map((p) => p.focus), ['api_key', 'api_key', 'api_key', 'base_url', 'base_url']));
check('old_names_gone', !m.PRESETS.some((p) => /datacenter|ollama/i.test(p.label + p.values.name)));
check('names_match_labels', m.PRESETS.every((p) => p.values.name === p.label));
check('protocols_valid', m.PRESETS.every((p) => m.isProtocol(p.values.protocol)));
check('only_claude_is_anthropic', same(m.PRESETS.filter((p) => p.values.protocol === 'anthropic').map((p) => p.id), ['claude']));
const keys = ['base_url', 'context_tokens', 'max_output_tokens', 'model', 'name', 'protocol', 'verify_tls', 'vision'];
check('value_keys', m.PRESETS.every((p) => same(Object.keys(p.values).sort(), keys)));
check('notes', m.PRESETS.every((p) => typeof p.note === 'string' && p.note.length > 20));

check('deepseek_unchanged', same(preset('deepseek').values, { name: 'DeepSeek', protocol: 'openai', base_url: 'https://api.deepseek.com/v1',
  model: 'deepseek-chat', context_tokens: 64000, max_output_tokens: 8192, vision: false, verify_tls: true }));
{
  const c = preset('claude');
  check('claude_values', same(c.values, { name: 'Claude', protocol: 'anthropic', base_url: 'https://api.anthropic.com',
    model: 'claude-opus-5-5', context_tokens: 1000000, max_output_tokens: 64000, vision: true, verify_tls: true }), JSON.stringify(c.values));
  check('claude_note_models', ['claude-fable-5-2', 'claude-sonnet-5-5', 'claude-haiku-5-5'].every((id) => c.note.includes(id))
    && /claude-fable-5-2 \(most capable\)/.test(c.note) && /cheaper and faster/.test(c.note));
  check('claude_no_dated_ids', !/claude-[a-z]+-[\d-]*20\d{6}/.test(JSON.stringify(c)));
  check('claude_url_is_constant', c.values.base_url === m.ANTHROPIC_BASE_URL);
}
{
  const o = preset('openai');
  check('openai_values', o.values.protocol === 'openai' && o.values.base_url === 'https://api.openai.com/v1' && o.values.vision === true);
  check('openai_model_empty', o.values.model === '');
  check('openai_note_list_models', o.note.includes('LIST MODELS') && /key/i.test(o.note));
  check('openai_names_no_model', !/gpt|o\d|davinci/i.test(JSON.stringify(o)), JSON.stringify(o));
}
{
  const c = preset('corporate');
  check('corporate_values', same(c.values, { name: 'Corporate', protocol: 'openai', base_url: 'https://llm.example.internal/v1', model: '',
    context_tokens: 32000, max_output_tokens: 4096, vision: false, verify_tls: true }));
  check('corporate_note', ['vLLM', 'TGI', 'LiteLLM'].every((w) => c.note.includes(w)) && /gateway/.test(c.note));
  const l = preset('local');
  check('local_values', same(l.values, { name: 'Local', protocol: 'openai', base_url: '', model: '',
    context_tokens: 8192, max_output_tokens: 2048, vision: false, verify_tls: true }));
  check('local_note', ['Ollama', 'LM Studio', 'vLLM', 'listen on the network'].every((w) => l.note.includes(w)));
  check('local_examples_are_examples', /^e\.g\. http:/.test(l.examples.base_url) && /^e\.g\. /.test(l.examples.model));
  check('no_made_up_host', !/:\/\/host\b|llama3/.test(JSON.stringify(m.PRESETS)));
  check('local_needs_an_address', throws(() => m.checkProvider(body(l.values)), 'base URL'));
}

// --- the Local preset's guide, by platform -----------------------------------------------
{
  const mac = m.localGuide('lima', []);
  const pc = m.localGuide('wsl', []);
  check('guide_lima', mac.command === '~/.cybertron/bin/cybertron local-llm' && /Terminal on the Mac/.test(mac.where)
    && /does not need to listen on the network/.test(mac.after) && /adds the provider by itself/.test(mac.after), JSON.stringify(mac));
  check('guide_wsl', pc.command === 'powershell -ExecutionPolicy Bypass -File .\\windows\\Setup-LocalLLM.ps1'
    && /PowerShell/.test(pc.where) && !/Mac/.test(JSON.stringify(pc)), JSON.stringify(pc));
  check('guide_manual', [mac, pc].every((g) => /LM Studio, vLLM/.test(g.manual)));
  check('guide_others', ['linux', '', undefined, 'toString'].every((p) => m.localGuide(p, []) === null));
  const at = (base_url) => [{ id: 1, name: 'Mine', base_url }];
  const done = (platform, url) => /already set up/.test(m.localGuide(platform, at(url)).title);
  check('guide_existing', done('lima', 'http://127.0.0.1:11434/v1') && done('wsl', 'http://127.0.0.1:11434/v1/')
    && done('lima', 'http://localhost:11434/v1') && done('wsl', 'http://windows-host.cybertron.internal:11434/v1'));
  check('guide_not_existing', !done('lima', 'http://192.168.1.20:11434/v1') && !done('lima', 'http://127.0.0.1:1234/v1')
    && !done('lima', 'http://127.0.0.1:11434.example/v1') && !done('lima', ''));
  const again = m.localGuide('lima', at('http://127.0.0.1:11434/v1'));
  const login = [m.localGuide('lima', [], true), m.localGuide('wsl', [], true), m.localGuide('lima', at('http://127.0.0.1:11434/v1'), true)];
  check('guide_password_login', login.every((g) => !/by itself|do not need to fill in/.test(JSON.stringify(g))
    && /prints the base URL, model and context size/.test(g.after) && /form below/.test(g.after))
    && login[0].command === mac.command, JSON.stringify(login));
  check('guide_existing_names_it', again.text.includes('"Mine"') && again.command === mac.command);
}

// --- protocol ----------------------------------------------------------------------------
check('protocol_options', same(m.PROTOCOLS.map(([v, l]) => [v, l]), [['openai', 'OpenAI-compatible'], ['anthropic', 'Claude (Anthropic)']]));
check('protocol_of', m.protocolOf({ protocol: 'anthropic' }) === 'anthropic' && m.protocolOf({}) === 'openai'
  && m.protocolOf({ protocol: 'grpc' }) === 'openai' && m.protocolOf(null) === 'openai');
{
  const o = m.protocolTexts('openai');
  const a = m.protocolTexts('anthropic');
  check('hint_v1_only_openai', o.baseUrlHint.includes('/v1') && !a.baseUrlHint.includes('/v1'), a.baseUrlHint);
  check('hint_anthropic_default', a.baseUrlHint.includes('https://api.anthropic.com') && a.baseUrlPlaceholder === 'https://api.anthropic.com');
  check('key_placeholders', o.keyPlaceholder.startsWith('sk-…') && a.keyPlaceholder.startsWith('sk-ant-…') && o.keyPlaceholder !== a.keyPlaceholder);
  check('key_stored', m.protocolTexts('openai', { hasKey: true }).keyPlaceholder.includes('stored')
    && m.protocolTexts('anthropic', { hasKey: true }).keyPlaceholder.includes('stored'));
  check('temperature_hint', o.temperatureHint === '' && /not sent/i.test(a.temperatureHint));
  // ...and says when it IS sent (an older anthropic-version header) and that the range is then 0–1
  check('temperature_hint_older_version', /anthropic-version/.test(a.temperatureHint) && a.temperatureHint.includes('0–1')
    && a.temperatureHint.includes('2026-10-21'), a.temperatureHint);
  check('model_placeholder', o.modelPlaceholder === 'deepseek-chat' && a.modelPlaceholder === 'claude-opus-5-5');
  check('extra_placeholders_are_json', [o, a].every((t) => { try { return typeof JSON.parse(t.extraPlaceholder) === 'object'; } catch { return false; } }));
  check('extra_no_sampling_for_claude', !/top_p|temperature/.test(a.extraPlaceholder + a.extraHint));
}

// --- validation --------------------------------------------------------------------------
check('valid_openai', m.checkProvider(body()).model === 'm');
check('needs_name', throws(() => m.checkProvider(body({ name: '' })), 'name'));
check('needs_protocol', throws(() => m.checkProvider(body({ protocol: 'OpenAI' })), 'protocol')
  && throws(() => m.checkProvider(body({ protocol: undefined })), 'protocol'));
check('openai_needs_url', throws(() => m.checkProvider(body({ base_url: '' })), 'base URL'));
check('anthropic_empty_url_ok', m.checkProvider(body({ protocol: 'anthropic', base_url: '' })).base_url === '');
check('anthropic_bad_url', throws(() => m.checkProvider(body({ protocol: 'anthropic', base_url: 'api.anthropic.com' })), 'base URL'));
check('needs_model', throws(() => m.checkProvider(body({ model: '' })), 'default model')
  && throws(() => m.checkProvider(body({ model: m.MODEL_UNSET })), 'default model'));
check('draft_without_model', m.checkProvider(body({ model: '' }), { draft: true }).model === m.MODEL_UNSET);
check('draft_keeps_model', m.checkProvider(body({ model: 'x' }), { draft: true }).model === 'x');
check('draft_still_validates', throws(() => m.checkProvider(body({ model: '', base_url: 'nope' }), { draft: true }), 'base URL'));
check('model_unset_is_plain', /^[a-z-]{3,40}$/.test(m.MODEL_UNSET));
// A saved provider: an empty model field is left out of the body, so the stored model survives.
{
  const kept = m.checkProvider(body({ model: '' }), { draft: true, saved: true });
  check('saved_draft_omits_model', !('model' in kept) && kept.name === 'P', JSON.stringify(kept));
  const placeholder = m.checkProvider(body({ model: m.MODEL_UNSET }), { draft: true, saved: true });
  check('saved_draft_never_sends_placeholder', !('model' in placeholder));
  check('saved_draft_sends_a_typed_model', m.checkProvider(body({ model: 'x' }), { draft: true, saved: true }).model === 'x');
  check('saved_save_still_needs_model', throws(() => m.checkProvider(body({ model: '' }), { saved: true }), 'default model'));
}
check('model_of', m.modelOf({ model: 'deepseek-chat' }) === 'deepseek-chat' && m.modelOf({ model: m.MODEL_UNSET }) === ''
  && m.modelOf({ model: ` ${m.MODEL_UNSET} ` }) === '' && m.modelOf({}) === '' && m.modelOf(null) === '' && m.modelOf({ model: '' }) === '');
check('no_model_hint', /Save/.test(m.NO_MODEL_HINT) && /no model/i.test(m.NO_MODEL_HINT));
check('numbers', throws(() => m.checkProvider(body({ context_tokens: 999 })), 'Context tokens')
  && throws(() => m.checkProvider(body({ max_output_tokens: 1.5 })), 'Max output')
  && throws(() => m.checkProvider(body({ temperature: 3 })), 'Temperature'));
check('header_values', throws(() => m.checkProvider(body({ headers: { 'X-A': 1 } })), 'X-A'));
check('every_preset_saves_once_filled', m.PRESETS.every((p) => {
  try { m.checkProvider(body({ ...p.values, model: p.values.model || 'picked', base_url: p.values.base_url || 'http://192.168.1.20:11434/v1' })); return true; } catch { return false; }
}));

console.log(JSON.stringify(results));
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


class ProviderPresetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if node is None:
            raise unittest.SkipTest("Node.js >= 22 is not installed on this machine")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS,
                              capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f"node harness failed:\n{proc.stderr}")
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def _ok(self, *names):
        for name in names:
            self.assertIn(name, self.results)
            self.assertIs(self.results[name], True, f"{name}: {self.results[name]}")

    def test_five_presets_in_two_groups(self):
        self._ok("groups", "flat_ids", "flat_focus", "old_names_gone", "names_match_labels", "protocols_valid",
                 "only_claude_is_anthropic", "value_keys", "notes")

    def test_cloud_presets(self):
        self._ok("deepseek_unchanged", "claude_values", "claude_note_models", "claude_no_dated_ids",
                 "claude_url_is_constant", "openai_values", "openai_model_empty", "openai_note_list_models",
                 "openai_names_no_model")

    def test_own_presets(self):
        self._ok("corporate_values", "corporate_note", "local_values", "local_note", "local_examples_are_examples",
                 "no_made_up_host", "local_needs_an_address")

    def test_local_preset_guides_by_platform(self):
        self._ok("guide_lima", "guide_wsl", "guide_manual", "guide_others", "guide_existing", "guide_not_existing",
                 "guide_existing_names_it", "guide_password_login")
        self.assertIn("localGuide(platform, state.providers, authMode() === 'password')",
                      (WEB / "js" / "views" / "settings.js").read_text(encoding="utf-8"))

    def test_protocol_changes_the_hints(self):
        self._ok("protocol_options", "protocol_of", "hint_v1_only_openai", "hint_anthropic_default", "key_placeholders",
                 "key_stored", "temperature_hint", "temperature_hint_older_version", "model_placeholder", "extra_placeholders_are_json",
                 "extra_no_sampling_for_claude")

    def test_validation_follows_the_protocol(self):
        self._ok("valid_openai", "needs_name", "needs_protocol", "openai_needs_url", "anthropic_empty_url_ok",
                 "anthropic_bad_url", "needs_model", "numbers", "header_values", "every_preset_saves_once_filled")

    def test_list_models_can_add_a_provider_without_a_model(self):
        self._ok("draft_without_model", "draft_keeps_model", "draft_still_validates", "model_unset_is_plain")

    def test_list_models_never_overwrites_the_model_of_a_saved_provider(self):
        self._ok("saved_draft_omits_model", "saved_draft_never_sends_placeholder", "saved_draft_sends_a_typed_model",
                 "saved_save_still_needs_model")

    def test_placeholder_model_reads_as_no_model(self):
        self._ok("model_of", "no_model_hint")

    def test_every_check_passed(self):
        failed = {k: v for k, v in self.results.items() if v is not True}
        self.assertEqual(failed, {})


class ProviderFormSourceTests(unittest.TestCase):
    """How settings.js uses the presets (no browser needed)."""

    @classmethod
    def setUpClass(cls):
        cls.src = (WEB / "js" / "views" / "settings.js").read_text(encoding="utf-8")
        cls.presets = (WEB / "js" / "provider-presets.js").read_text(encoding="utf-8")

    def test_presets_live_in_the_shared_module(self):
        self.assertIn("from '../provider-presets.js'", self.src)
        self.assertNotIn("const PRESETS", self.src)
        for old in ("Datacenter", "datacenter", "Ollama", "'ollama'"):
            self.assertNotIn(old, self.src)
        self.assertIsNone(re.search(r"\b(document|window)\.", self.presets))    # loadable without a DOM

    def test_presets_are_chip_buttons_in_labelled_groups_not_a_dropdown(self):
        block = self.src[self.src.index("const presetGroup = "):self.src.index("function collect(")]
        self.assertNotIn("'select'", block)
        self.assertIn("role: 'group', 'aria-labelledby': labelId", block)
        self.assertIn("type: 'button', class: 'chip', 'aria-pressed': 'false'", block)
        self.assertIn("PRESET_GROUPS.map(presetGroup)", block)
        self.assertIn("text: 'Start from a preset'", block)

    def test_preset_sets_protocol_and_focus(self):
        block = self.src[self.src.index("function applyPreset("):self.src.index("const presetGroup = ")]
        self.assertIn("protocol.value = v.protocol;", block)
        self.assertIn("applyProtocol(v.protocol);", block)
        self.assertIn("(group.focus === 'api_key' ? apiKey : baseUrl).focus();", block)
        self.assertIn("setAttribute('aria-pressed', String(other === chip))", block)
        # a grid with a guided setup: nothing to type, so no field takes the focus
        self.assertLess(block.index("if (hasGuide) return;"), block.index("baseUrl).focus();"))

    def test_guide_commands_are_the_documented_ones(self):
        # Each platform's guided command is documented where that platform ships. The Mac edition
        # carries mac/, the Windows edition windows/; the two repositories keep only their own.
        if (REPO / "mac").is_dir():
            mac = (REPO / "README.md").read_text(encoding="utf-8")
            self.assertIn("~/.cybertron/bin/cybertron local-llm", mac)
        if (REPO / "windows").is_dir():
            windows = (REPO / "windows" / "README.md").read_text(encoding="utf-8")
            self.assertIn("powershell -ExecutionPolicy Bypass -File .\\windows\\Setup-LocalLLM.ps1\n", windows)

    def test_guide_follows_the_platform_and_the_provider_list(self):
        self.assertIn("fetchHost().then((host) => {", self.src)
        handler = self.src[self.src.index("subs.on('providers', () => {"):].split("});", 1)[0]
        self.assertIn("renderGuide();", handler)
        self.assertNotIn("show()", handler)    # an unsaved form stays

    def test_protocol_control_is_a_labelled_radio_group_that_is_saved(self):
        self.assertIn("segmented('Protocol', PROTOCOLS, protocolOf(p), applyProtocol)", self.src)
        self.assertIn("protocol.node.setAttribute('aria-labelledby', protocolLabel.id);", self.src)
        self.assertIn("protocol: protocol.value,", self.src)
        self.assertIn("protocol: 'openai'", self.src[self.src.index("const BLANK = "):].split("\n", 1)[0])
        self.assertRegex(self.src, r"result,\s+presets,\s+carriedNote,\s+protocolField,")
        self.assertIn("checkProvider(body, { draft, saved: !isNew });", self.src)
        # The protocol-specific hint texts come from the module, not from fixed strings here.
        self.assertNotIn("normally ending in /v1", self.src)
        self.assertNotIn("sk-…", self.src)

    def test_list_models_saves_the_form_first(self):
        handler = self.src[self.src.index("modelsBtn.addEventListener('click'"):self.src.index("delBtn?.addEventListener")]
        self.assertIn("save(modelsBtn, { draft: true })", handler)
        self.assertNotIn("Add the provider first", self.src)
        self.assertIn("value: modelOf(p), spellcheck", self.src)

    def test_list_models_on_a_saved_provider_keeps_its_model_and_the_form(self):
        # the body of a saved provider is checked as such (see saved_draft_omits_model)
        self.assertIn("checkProvider(body, { draft, saved: !isNew });", self.src)
        handler = self.src[self.src.index("modelsBtn.addEventListener('click'"):self.src.index("delBtn?.addEventListener")]
        saved = handler[handler.index("if (!isNew) {"):handler.index("show({")]
        self.assertIn("loadModels();", saved)                       # in place: no re-render that refills the field
        self.assertIn("return;", saved)
        self.assertLess(handler.index("if (!isNew) {"), handler.index("show({"))

    def test_new_provider_saved_by_list_models_keeps_the_preset_note_and_says_what_is_missing(self):
        handler = self.src[self.src.index("modelsBtn.addEventListener('click'"):self.src.index("delBtn?.addEventListener")]
        self.assertIn("show({ listModels: true, note: presetNote.hidden ? '' : presetNote.textContent });", handler)
        self.assertIn("function form(provider, { listModels = false, note = '' } = {})", self.src)
        self.assertIn("!isNew && note ? h('p', { class: 'hint preset-note', role: 'status', text: note })", self.src)
        self.assertRegex(self.src, r"presets,\s+carriedNote,\s+protocolField,")
        self.assertIn("!isNew && !modelOf(p) ? h('p', { class: 'hint no-model-hint', role: 'status', text: NO_MODEL_HINT })", self.src)
        self.assertIn("model, modelList, noModel),", self.src)
        self.assertIn("then press Save.", self.src)

    def test_placeholder_model_never_shows_as_a_model_name(self):
        js = WEB / "js"
        forms = (js / "forms.js").read_text(encoding="utf-8")
        self.assertIn("import { modelOf } from './provider-presets.js';", forms)
        self.assertIn("${modelOf(p) || 'no model'}", forms)
        choice = (js / "model-choice.js").read_text(encoding="utf-8")
        self.assertIn("${modelOf(provider) || 'none chosen yet'}", choice)
        self.assertIsNone(re.search(r"\b(p|provider)\.model\b", forms + choice))
        self.assertIn("modelOf(p) || 'no model'", self.src)
        self.assertNotIn("MODEL_UNSET", self.src)
        app = (js / "app.js").read_text(encoding="utf-8")
        self.assertIn("const hasProvider = state.providers.some((p) => modelOf(p));", app)
        self.assertIn("step(hasProvider, 1, 'Connect a model'", app)
        # the server knows the same placeholder
        llm_src = (REPO / "server" / "cybertron" / "llm.py").read_text(encoding="utf-8")
        placeholder = re.search(r"MODEL_UNSET = '([^']+)'", self.presets).group(1)
        self.assertIn('MODEL_UNSET = "%s"' % placeholder, llm_src)

    def test_readme_reachability_check_matches_the_protocol(self):
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("**Provider TEST fails.**"):][:900]
        self.assertIn("`curl -v <base_url>/models` for protocol `openai`", section)
        self.assertIn("`curl -v <base_url>/v1/models`", section)
        self.assertIn("https://api.anthropic.com/v1/models", section)

    def test_new_classes_are_styled_without_inline_styles(self):
        css = (WEB / "css" / "views.css").read_text(encoding="utf-8")
        for name in ("preset-groups", "preset-group", "preset-group-label", "preset-group-hint"):
            self.assertRegex(css, rf"\.{name}[\s{{+]")
        self.assertIsNone(re.search(r"\bstyle\s*[:=]", self.src))
        self.assertIsNone(re.search(r"\bstyle\s*[:=]", self.presets))

    def test_docs_name_the_new_presets(self):
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("## Connecting an LLM"):]
        section = section[:section.index("\n## ", 5)]
        for word in ("**DeepSeek**", "**Claude**", "**OpenAI**", "**Corporate**", "**Local**", "LM Studio", "claude-fable-5-2"):
            self.assertIn(word, section)
        self.assertNotIn("datacenter", section.lower())
        spec = (REPO / "SPEC.md").read_text(encoding="utf-8")
        ui = spec[spec.index("- **Global settings**"):][:900]
        for word in ("Cloud", "Claude", "OpenAI", "Corporate", "Local", "Protocol"):
            self.assertIn(word, ui)
        self.assertNotIn("datacenter endpoint", ui)
        self.assertNotIn("datacenter endpoint", (WEB / "js" / "app.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
