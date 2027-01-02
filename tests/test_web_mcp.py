"""Behaviour tests for the MCP parts of the web UI: tool-card labels (web/js/tools.js), the
resource draft model (web/js/resource-model.js) and the store's ``resources.updated`` event.

Like test_web_messages.py these run the real ES modules under Node (>= 22) when it is on the
dev machine and are skipped otherwise. Nothing here is needed on the VM.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);
globalThis.window = globalThis;

const tools = await mod('tools.js');
const model = await mod('resource-model.js');
const store = await mod('store.js');
const results = {};
function check(name, cond, detail = '') {
  results[name] = cond ? true : `FAILED ${detail}`;
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

// --- tool cards --------------------------------------------------------------------------
check('label_mcp', tools.toolLabel('mcp__github__create_issue') === 'MCP GITHUB · create_issue', tools.toolLabel('mcp__github__create_issue'));
check('label_mcp_slug_words', tools.toolLabel('mcp__build_nas__list') === 'MCP BUILD NAS · list');
check('label_mcp_tool_with_double_underscore', same(tools.mcpTool('mcp__srv__a__b'), { server: 'srv', tool: 'a__b' }));
check('label_builtin_unchanged', tools.toolLabel('shell_exec') === 'SHELL EXEC' && tools.toolLabel('') === 'TOOL');
check('not_mcp', tools.mcpTool('shell_exec') === null && tools.mcpTool('mcp__only') === null && tools.mcpTool(null) === null);
check('icon_mcp', tools.toolIcon('mcp__github__create_issue') === 'plug' && tools.toolIcon('shell_exec') === 'terminal');
check('summary_mcp', tools.toolSummary('mcp__mock__add', { a: 2, b: 3 }) === 'a=2 b=3');
check('summary_mcp_nested', tools.toolSummary('mcp__mock__echo', { text: 'hi', opts: { n: 1 }, none: null }) === 'text=hi opts={"n":1} none=null');
check('summary_mcp_no_args', tools.toolSummary('mcp__mock__fail', {}) === '' && tools.toolSummary('mcp__mock__fail', null) === '');

// --- drafts ------------------------------------------------------------------------------
const http = {
  id: 7, name: 'GitHub', kind: 'mcp', location: '', notes: 'issues', env: {}, env_keys: [], scope: 'program',
  mcp: {
    transport: 'http', enabled: true, timeout_seconds: 45, disabled_tools: ['fail'], url: 'https://mcp.example.com/mcp',
    headers: { Authorization: '' }, header_keys: ['Authorization'], verify_tls: false,
    status: 'ok', last_error: '', fetched_at: '2026-01-01T00:00:00Z', server: { name: 'gh', version: '1', protocol: '2025-11-25' },
    tools: [{ name: 'echo', description: 'Echo', enabled: true, exposed_as: 'mcp__github__echo' }, { name: 'fail', description: '', enabled: false, exposed_as: null }],
    tool_count: 2, dropped_tools: 0, slug: 'github',
  },
};
{
  const draft = model.toDraft(http);
  const out = model.toPayload(draft);
  check('http_round_trip', same(out, {
    name: 'GitHub', kind: 'mcp', location: '', notes: 'issues', env: {}, id: 7,
    mcp: { transport: 'http', enabled: true, timeout_seconds: 45, disabled_tools: ['fail'], url: 'https://mcp.example.com/mcp', headers: { Authorization: '' }, verify_tls: false },
  }), JSON.stringify(out));
  check('http_stored_header_is_kept_blank', draft.mcp.headers[0].stored === true && draft.mcp.headers[0].value === '');
  check('http_payload_has_no_state', !('tools' in out.mcp) && !('status' in out.mcp) && !('command' in out.mcp));
  check('http_valid', model.validateDrafts([draft]) === '');
  const facts = model.mcpFacts(draft);
  check('facts', facts.transport === 'HTTP' && facts.tools === '1 of 2 tools' && facts.status === 'ok', JSON.stringify(facts));
  draft.mcp.disabled.delete('fail');
  check('facts_all_on', model.mcpFacts(draft).tools === '2 tools');
  check('toggle_reaches_payload', same(model.toPayload(draft).mcp.disabled_tools, []));
  draft.mcp.enabled = false;
  check('facts_off', model.mcpFacts(draft).status === 'off');
  draft.mcp.headers.push({ name: 'X-Key', value: '', stored: false });
  check('new_header_needs_value', /X-Key/.test(model.validateDrafts([draft])));
  draft.mcp.headers[1].value = 's3cret';
  check('new_header_sent', same(model.toPayload(draft).mcp.headers, { Authorization: '', 'X-Key': 's3cret' }));
  draft.mcp.headers.push({ name: 'authorization', value: 'x', stored: false });
  check('duplicate_header_any_case', /listed twice/.test(model.validateDrafts([draft])));
  draft.mcp.headers.pop();
  draft.mcp.headers.push({ name: 'Bad Name', value: 'x', stored: false });
  check('bad_header_name', /not a valid header name/.test(model.validateDrafts([draft])));
  draft.mcp.headers.pop();
  draft.mcp.url = 'ftp://example.com';
  check('bad_url', /http:\/\/ or https:\/\//.test(model.validateDrafts([draft])));
  draft.mcp.url = 'http://127.0.0.1:8098/mcp';
  for (const bad of ['4', '601', '7.5', '', 'abc']) {
    draft.mcp.timeout = bad;
    check(`bad_timeout_${bad || 'empty'}`, /timeout/.test(model.validateDrafts([draft])));
  }
  draft.mcp.timeout = '5';
  check('min_timeout_ok', model.validateDrafts([draft]) === '');
}
{
  const draft = model.toDraft({
    id: 3, name: 'Files', kind: 'mcp', mcp: { transport: 'stdio', command: 'npx', args: ['-y', 'pkg name', '/srv'], env: { TOKEN: '' }, env_keys: ['TOKEN'], cwd: 'work', timeout_seconds: 60 },
  });
  check('stdio_args_one_per_line', draft.mcp.args === '-y\npkg name\n/srv');
  draft.mcp.args = '-y\r\n\n  pkg name\n/srv\n';
  const out = model.toPayload(draft);
  check('stdio_payload', same(out.mcp, { transport: 'stdio', enabled: true, timeout_seconds: 60, disabled_tools: [], command: 'npx', args: ['-y', '  pkg name', '/srv'], env: { TOKEN: '' }, cwd: 'work' }), JSON.stringify(out.mcp));
  check('stdio_payload_has_no_http_fields', !('url' in out.mcp) && !('headers' in out.mcp));
  check('stdio_untested_facts', same(model.mcpFacts(draft), { transport: 'Command', target: 'npx', tools: 'tools unknown', status: 'untested' }));
  draft.mcp.command = '  ';
  check('stdio_needs_command', /needs a command/.test(model.validateDrafts([draft])));
}
{
  const draft = model.toDraft({ id: 1, name: 'NAS', kind: 'smb', location: ' smb://nas ', notes: '', env: { NAS_PASSWORD: '' }, env_keys: ['NAS_PASSWORD'] });
  const out = model.toPayload(draft);
  check('plain_resource_unchanged', same(out, { name: 'NAS', kind: 'smb', location: 'smb://nas', notes: '', env: { NAS_PASSWORD: '' }, id: 1 }), JSON.stringify(out));
  check('plain_resource_has_no_mcp', !('mcp' in out));
  const fresh = model.toDraft({});
  check('new_draft_defaults', fresh.id === null && fresh.kind === 'url' && fresh.mcp.transport === 'http' && fresh.mcp.enabled && fresh.mcp.timeout === '60' && fresh.mcp.verifyTls);
  check('new_draft_needs_name', model.validateDrafts([fresh]) === 'Every resource needs a name.');
  fresh.name = 'x';
  fresh.env.push({ name: 'lower', value: 'v', stored: false });
  check('bad_env_name', /not a valid variable name/.test(model.validateDrafts([fresh])));
  check('kinds_offer_mcp', model.KINDS.some(([value, label]) => value === 'mcp' && label === 'MCP server') && model.kindLabel('mcp') === 'MCP server');
  check('state_defaults', same(model.mcpState(null), { status: 'untested', lastError: '', fetchedAt: null, server: null, tools: [], changed: [], dropped: 0, slug: '', stateProgram: null }));
}

// --- "Test as program" is chosen per card, never one value for the whole list --------------------
{
  const programs = [{ id: 1, name: 'P1' }, { id: 2, name: 'P2' }];
  const stdio = (id, name, extra = {}) => model.toDraft({ id, name, kind: 'mcp', mcp: { transport: 'stdio', command: 'npx', ...extra } });
  const a = stdio(10, 'A');
  const b = stdio(11, 'B');
  check('test_program_defaults_to_first', model.pickTestProgram(a, programs) === 1 && model.pickTestProgram(b, programs) === 1);
  a.testProgram = 2; // the user picks P2 on card A
  check('test_program_per_card', model.pickTestProgram(a, programs) === 2 && model.pickTestProgram(b, programs) === 1);
  check('test_program_not_in_payload', !('testProgram' in model.toPayload(a)) && !('testProgram' in model.toPayload(a).mcp) && !('test_program' in model.toPayload(a).mcp));
  check('test_program_gone_program', model.pickTestProgram(a, [{ id: 1, name: 'P1' }]) === 1 && model.pickTestProgram(a, []) === null);
  const shown = stdio(12, 'C', { state_program_id: 2 });
  check('test_program_follows_shown_state', shown.state.stateProgram === 2 && model.pickTestProgram(shown, programs) === 2);
  const fresh = stdio(null, 'New');
  fresh.testProgram = 2;
  const after = model.keepTestPrograms([a, b, fresh], [stdio(10, 'A renamed'), stdio(11, 'B'), stdio(13, 'New')]);
  check('test_program_survives_reload', same(after.map((d) => d.testProgram), [2, null, 2]), JSON.stringify(after.map((d) => d.testProgram)));
}
{
  const risky = ['http://127.0.0.1:8098/mcp', 'http://localhost:3000', 'https://LOCALHOST:8443/x', 'http://[::1]:9000/mcp', 'http://app.localhost:1024/'];
  const fine = ['http://127.0.0.1/mcp', 'http://127.0.0.1:80/mcp', 'https://localhost/mcp', 'http://localhost:1023', 'https://mcp.example.com:8443/mcp', 'http://10.0.0.5:8098/mcp', '', 'nonsense', 'ftp://localhost:8000'];
  check('local_port_risk', risky.every((u) => model.localPortRisk(u)), JSON.stringify(risky.filter((u) => !model.localPortRisk(u))));
  check('local_port_fine', fine.every((u) => !model.localPortRisk(u)), JSON.stringify(fine.filter((u) => model.localPortRisk(u))));
}

// --- store ------------------------------------------------------------------------------
{
  const seen = [];
  store.on('resources', (change) => seen.push(change.program_id));
  store.applyEvent('resources.updated', { program_id: 4 });
  store.applyEvent('resources.updated', { program_id: null });
  store.applyEvent('resources.updated', {});
  check('resources_event', same(seen, [4, null, null]), JSON.stringify(seen));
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
        major = int(out.lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return exe if major >= 22 else None


class WebMcpTests(unittest.TestCase):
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

    def _ok(self, *names):
        for name in names:
            self.assertIn(name, self.results)
            self.assertIs(self.results[name], True, f"{name}: {self.results[name]}")

    def test_tool_cards_name_the_server_and_the_tool(self):
        self._ok("label_mcp", "label_mcp_slug_words", "label_mcp_tool_with_double_underscore",
                 "label_builtin_unchanged", "not_mcp", "icon_mcp")

    def test_tool_cards_summarise_arguments(self):
        self._ok("summary_mcp", "summary_mcp_nested", "summary_mcp_no_args")

    def test_http_server_round_trips_without_secrets_or_state(self):
        self._ok("http_round_trip", "http_stored_header_is_kept_blank", "http_payload_has_no_state", "http_valid",
                 "new_header_sent")

    def test_tool_switches_become_disabled_tools(self):
        self._ok("facts", "facts_all_on", "toggle_reaches_payload", "facts_off")

    def test_validation_catches_what_the_server_would_refuse(self):
        self._ok("new_header_needs_value", "duplicate_header_any_case", "bad_header_name", "bad_url",
                 "bad_timeout_4", "bad_timeout_601", "bad_timeout_7.5", "bad_timeout_empty", "bad_timeout_abc",
                 "min_timeout_ok", "stdio_needs_command", "new_draft_needs_name", "bad_env_name")

    def test_command_server_arguments_are_one_per_line(self):
        self._ok("stdio_args_one_per_line", "stdio_payload", "stdio_payload_has_no_http_fields",
                 "stdio_untested_facts")

    def test_other_kinds_are_sent_as_before(self):
        self._ok("plain_resource_unchanged", "plain_resource_has_no_mcp", "new_draft_defaults", "kinds_offer_mcp",
                 "state_defaults")

    def test_test_as_program_is_chosen_per_card(self):
        self._ok("test_program_defaults_to_first", "test_program_per_card", "test_program_not_in_payload", "test_program_gone_program",
                 "test_program_follows_shown_state", "test_program_survives_reload")
        source = (WEB / "js" / "views" / "resources.js").read_text(encoding="utf-8")
        self.assertNotIn("let testProgram", source)                 # no editor-wide selection any more
        self.assertIn("draft.testProgram = select.value", source)
        self.assertIn("pickTestProgram(target, eligiblePrograms(target))", source)    # only programs it is shared with

    def test_local_high_port_is_warned_about(self):
        self._ok("local_port_risk", "local_port_fine")
        source = (WEB / "js" / "views" / "resources.js").read_text(encoding="utf-8")
        self.assertIn("localPortRisk(urlInput.value)", source)
        self.assertIn("port below 1024", source)

    def test_accept_sends_the_digest_of_what_is_shown(self):
        """A changed or new tool is accepted one at a time, with the digest of the definition on
        the page (the server refuses a newer one), and its input schema is shown too."""
        source = (WEB / "js" / "views" / "resources.js").read_text(encoding="utf-8")
        self.assertIn("{ digests: { [tool.name]: tool.digest } }", source)
        self.assertNotIn("{ tools: names }", source)
        self.assertIn("JSON.stringify(tool.input_schema, null, 2)", source)
        self.assertIn("'New tool'", source)
        # the read-only shared group shows each pending tool in full, with its own button
        self.assertIn("function changedList(draft)", source)
        self.assertNotIn("acceptButton(draft, null", source)

    def test_resources_updated_reaches_the_views(self):
        self._ok("resources_event")

    def test_every_check_passed(self):
        failed = {k: v for k, v in self.results.items() if v is not True}
        self.assertEqual(failed, {})


if __name__ == "__main__":
    unittest.main()
