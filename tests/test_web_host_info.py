"""Settings > About, "Grid resources" (web/js/host-usage.js, web/js/views/settings.js, GET /api/host).

Behaviour part: runs the real host-usage.js module under Node (skipped without Node >= 22).
Static part: the block is fetched through the API wrapper, polls every 10 s and stops when the
tab is left.
"""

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
const m = await import(pathToFileURL(`${web}/js/host-usage.js`).href);
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${detail}`; };

const host = {
  platform: 'lima', cpus: 6, load: [0.42, 0.31, 0.2],
  memory: { total_mb: 5908, available_mb: 5482, used_pct: 7 }, swap: { total_mb: 0, used_mb: 0 },
  disks: [{ label: 'system', total_gb: 12.6, free_gb: 10.8, used_pct: 14 }],
  programs_running: 3, pressure: { memory: false, disk: false, cpu: false },
};
let rows = m.hostRows(host);
check('three_rows', rows.length === 3, JSON.stringify(rows));
check('memory_row', rows[0].label === 'Memory' && rows[0].pct === 7 && rows[0].text === '0.4 GB of 5.8 GB in use', JSON.stringify(rows[0]));
check('cpu_row', rows[1].label === 'CPU load' && rows[1].pct === 7 && rows[1].text.includes('on 6 CPUs'), JSON.stringify(rows[1]));
check('disk_row', rows[2].label === 'Disk' && rows[2].pct === 14 && rows[2].text === '10.8 GB free of 12.6 GB', JSON.stringify(rows[2]));
check('no_hint_without_pressure', m.pressureHint(host) === '');

const busy = { ...host, load: [30, 20, 10], pressure: { memory: true, disk: false, cpu: true },
  disks: [...host.disks, { label: 'data', total_gb: 100, free_gb: 50, used_pct: 50 }] };
rows = m.hostRows(busy);
check('cpu_pct_capped', rows[1].pct === 100);
check('hot_flags', rows[0].hot && rows[1].hot && !rows[2].hot);
check('data_disk_row', rows.length === 4 && rows[3].label === 'Data disk');
check('lima_hint', m.pressureHint(busy).includes('cybertron resources'));
check('wsl_hint', m.pressureHint({ ...busy, platform: 'wsl' }).includes('.wslconfig'));
check('linux_hint', m.pressureHint({ ...busy, platform: 'linux' }) === m.PRESSURE_HINTS.linux);
check('unknown_platform_hint', m.pressureHint({ ...busy, platform: 'zzz' }) === m.PRESSURE_HINTS.linux);

// the macOS dev fake and failed requests: nulls everywhere, dashes on screen, no exception
const empty = { platform: 'linux', cpus: null, load: null, memory: { total_mb: null, available_mb: null, used_pct: null },
  swap: {}, disks: [], programs_running: 0, pressure: { memory: false, disk: false, cpu: false } };
rows = m.hostRows(empty);
check('nulls_are_dashes', rows.length === 3 && rows.every((r) => r.text === '—' && r.pct === null), JSON.stringify(rows));
rows = m.hostRows(null);
check('no_answer_is_dashes', rows.length === 3 && rows.every((r) => r.text === '—'));
check('no_hint_on_null', m.pressureHint(null) === '');
console.log(JSON.stringify(results));
"""


class HostUsageBehaviour(unittest.TestCase):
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

    def test_all(self):
        self.assertTrue(self.results)
        for name, value in self.results.items():
            self.assertIs(value, True, f"{name}: {value}")


class HostUsageStatic(unittest.TestCase):
    def setUp(self):
        self.settings = (WEB / "js" / "views" / "settings.js").read_text(encoding="utf-8")
        self.api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
        self.usage = (WEB / "js" / "host-usage.js").read_text(encoding="utf-8")

    def test_fetch_helper(self):
        self.assertRegex(self.api, r"export function fetchHost\(options = \{\}\) \{\n  return request\('GET', '/api/host'")
        self.assertIn("fetchHost", self.settings)
        self.assertNotIn("fetch(", self.usage)
        self.assertNotIn("document", self.usage)

    def test_polls_every_ten_seconds_and_stops_on_destroy(self):
        self.assertIn("const HOST_POLL_MS = 10000;", self.settings)
        block = self.settings[self.settings.index("function hostBlock()"):self.settings.index("function aboutCard(")]
        self.assertIn("setTimeout(load, HOST_POLL_MS)", block)
        self.assertRegex(block, r"destroy\(\) \{ dead = true; if \(timer\) clearTimeout\(timer\)")
        self.assertIn("if (!dead) timer = setTimeout", block)
        # both variants of the account tab hand their destroy to the block
        tab = self.settings[self.settings.index("function accountTab("):self.settings.index("// --- modal")]
        self.assertEqual(tab.count("aboutCard(parts)"), 2)
        self.assertEqual(tab.count("return { destroy };"), 2)
        self.assertNotIn("destroy() {}", tab)

    def test_no_style_attribute(self):
        block = self.settings[self.settings.index("function hostBlock()"):self.settings.index("function aboutCard(")]
        self.assertNotRegex(block, r"\bstyle:")
        self.assertIn("fill.style.width", block)

    def test_hints_name_the_right_tool(self):
        self.assertIn("cybertron resources", self.usage)
        self.assertRegex(self.usage, r"lima:|wsl:|linux:")
        for key in ("lima", "wsl", "linux"):
            self.assertRegex(self.usage, r"\b%s: '" % key)


if __name__ == "__main__":
    unittest.main()
