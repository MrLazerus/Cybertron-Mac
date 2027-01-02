"""Settings > Stored secrets and the switch "Keep the secrets from the program" (web/js/secrets-model.js,
web/js/resource-model.js, tools.js as real ES modules under Node >= 22, skipped otherwise), and where they are wired in."""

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

const s = await mod('secrets-model.js');
const model = await mod('resource-model.js');
const tools = await mod('tools.js');
const results = {};
function check(name, cond, detail = '') { results[name] = cond ? true : `FAILED ${detail}`; }
const norm = s.normalizeSecrets;

const stored = (over = {}) => model.toDraft({ id: 3, name: 'Shop', kind: 'api', location: 'https://shop.example/v1', env_keys: ['SHOP_KEY'],
  delivery: 'server', ...over });
check('alert', s.secretsAlert(norm({ state: 'locked' })) === 'Secrets locked' && s.secretsAlert(norm({ state: 'ready' })) === ''
  && s.secretsAlert(norm({ state: 'ready', lost: [{}] })) === 'Re-enter secrets' && s.secretsAlert(norm({ state: 'plain' })) !== '');
check('old_server', s.secretsAlert(norm(null)) === '' && s.secretsAlert(norm({ error: 'x' })) === '' && !norm('x').known);
check('summary', s.secretsSummary(norm({ state: 'ready', store: 'host' })).kind === 'ok'
  && s.secretsSummary(norm({ state: 'locked', message: 'M' })).text === 'M' && s.secretsSummary(norm({})).kind === 'warn');
check('leftovers', /older values/.test(s.secretsSummary(norm({ state: 'ready', store: 'host', compacted: false })).text)
  && ![true, undefined].some((compacted) => /older values/.test(s.secretsSummary(norm({ state: 'ready', compacted })).text)));
check('reenter', model.reenter(stored()).length === 0 && model.reenter(Object.assign(stored(), { keep: false })).length === 1
  && model.reenter(Object.assign(stored(), { location: 'https://other.example/' })).length === 1);
check('place', s.secretPlace({ kind: 'provider', id: 1, name: 'P', fields: ['API key'] }) === 'Provider P: API key'
  && s.secretPlace({ kind: 'resource', id: 4 }) === 'Resource 4');
check('origin', s.webOrigin(' https://Shop.example/v1 ') === 'https://shop.example' && s.webOrigin('http://a:8080/') === 'http://a:8080'
  && ['', 'db:5432', 'ssh://a', 'https://u:p@a/', 'nonsense', null].every((x) => s.webOrigin(x) === ''));
check('info', ['does', 'changes', 'undo'].every((key) => s.KEEP_INFO[key].length > 20));
check('question', s.keepQuestion(true, 'https://shop.example/x').message.includes('https://shop.example ') && /again/.test(s.keepQuestion(false, '').detail));
check('grant', s.grantResource('secret_http_request@12-abcdef012345') === 12 && s.grantResource('secret_http_request') === null
  && s.grantResource('shell_exec') === null);

check('round_trip', model.toPayload(stored()).delivery === 'server' && !('delivery' in model.toPayload(stored({ delivery: undefined })))
  && !('delivery' in model.toPayload(model.toDraft({}))));
check('unchanged_is_fine', model.validateDrafts([stored()]) === '');
let d = stored();
d.location = 'https://other.example/';
check('other_address', /SHOP_KEY/.test(model.validateDrafts([d])) && /address changed/.test(model.validateDrafts([d])), model.validateDrafts([d]));
d.env[0].value = 'x';
check('other_address_entered', model.validateDrafts([d]) === '');
d = stored();
d.location = 'https://shop.example/v2';
check('same_address', model.validateDrafts([d]) === '');
d = stored();
d.keep = false;
check('switched_off', /not handed over/.test(model.validateDrafts([d])) && model.toPayload(d).delivery === 'program', model.validateDrafts([d]));
d = stored({ delivery: 'program' });
d.keep = true;
check('switched_on', model.validateDrafts([d]) === '' && model.toPayload(d).delivery === 'server' && model.toPayload(d).env.SHOP_KEY === '');
d.location = 'db:5432';
check('needs_web_address', /web address/.test(model.validateDrafts([d])));
d = stored();
d.kind = 'mcp';
d.mcp.url = 'https://shop.example/mcp';
check('mcp_never', model.toPayload(d).delivery === 'program' && /SHOP_KEY/.test(model.validateDrafts([d])));

const args = { resource: 'Shop', method: 'POST', url: '/v1/x', auth: { type: 'bearer', variable: 'SHOP_KEY' } };
check('tool', tools.toolLabel('secret_http_request') === 'REQUEST WITH A SECRET' && tools.toolIcon('secret_http_request') === 'key'
  && tools.toolSummary('secret_http_request', args) === 'POST /v1/x · Shop (SHOP_KEY)', tools.toolSummary('secret_http_request', args));
check('tool_odd_args', typeof tools.toolSummary('secret_http_request', { auth: null }) === 'string');
console.log(JSON.stringify(results));
"""


class SecretsModelTests(unittest.TestCase):
    def test_in_node(self):
        node = _node()
        if not node:
            self.skipTest("Node 22 or later is not installed")
        done = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        results = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertGreater(len(results), 15)
        self.assertEqual({name: value for name, value in results.items() if value is not True}, {})


class WiringTests(unittest.TestCase):
    def read(self, name):
        return (WEB / name).read_text(encoding="utf-8")

    def test_the_section_is_where_the_texts_of_the_server_say(self):
        self.assertIn("label: 'Stored secrets', mount: mountSecrets", self.read("js/views/settings.js"))
        self.assertIn('id="btn-secrets"', self.read("index.html"))
        self.assertIn("case 'secrets.updated':", self.read("js/store.js"))

    def test_the_explanation_is_a_button_outside_of_the_label_of_the_switch(self):
        text = self.read("js/views/secrets.js")
        self.assertIn("import { infoButton } from '../info.js';", text)       # the one that every switch has
        self.assertIn("infoButton({ name: KEEP_TITLE, ...KEEP_INFO })", text)
        label = re.search(r"h\('label', \{ class: 'toggle-row' \},.*?hint\)\),", text, re.S).group()
        self.assertNotIn("info", label)
        self.assertIn("confirmDialog(keepQuestion(wanted", text)

    def test_a_question_keeps_the_list_from_being_replaced(self):
        text = self.read("js/views/resources.js")
        self.assertIn("{ hold, current: () => !destroyed && drafts.includes(draft) }", text)
        self.assertIn("hold(async () => {", self.read("js/views/secrets.js"))
        self.assertIn("again: () => reenter(draft)", text)

    def test_no_markup_is_built_from_text(self):
        for name in ("js/views/secrets.js", "js/secrets-model.js"):
            self.assertNotRegex(self.read(name), r"innerHTML|outerHTML|insertAdjacentHTML|document\.write")


if __name__ == "__main__":
    unittest.main()
