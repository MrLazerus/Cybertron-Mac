"""web/js/feature-toggle.js (SPEC section 5): the switch that asks first, and the information button.

Runs the module under Node >= 22 with the small fake DOM of test_web_updates.py. How it looks, and what Esc does to
the dialog around it, needs a real browser.
"""

from __future__ import annotations

import re
import unittest

from test_web_static import strip_js_comments
from test_web_updates import VIEW, WEB, _Harness

DOM = VIEW[:VIEW.index("// --- a server ---")]

SOURCE = DOM + r"""
const results = {};
const check = (name, cond, detail = '') => { results[name] = cond ? true : `FAILED ${JSON.stringify(detail)}`; };
const { featureToggle, withInfo } = await mod('feature-toggle.js');
const click = async (node) => { let stopped = false; node.fire('click', { preventDefault() { stopped = true; } }); await flush(); return stopped; };
const info = { does: 'It does this.', changes: '<b>Nothing</b>', off: 'Click it.' };

let answer = true;
let state = false;
let fail = null;
let hold = null;
const calls = [];
const t = featureToggle({
  title: 'Some feature', hint: 'A hint.', info,
  ask: async () => { calls.push('ask'); return answer; },
  apply: async (on) => { calls.push(on); await hold; if (fail) throw fail; state = on; return state; },
});
body.append(t.node);
const all = t.node.all();
const label = all.find((n) => n.tagName === 'LABEL');
const btn = all.find((n) => n.tagName === 'BUTTON');
const panel = all.find((n) => n.className === 'info-panel');
const title = all.find((n) => n.className === 'toggle-title');
check('button_is_outside_the_label', !label.contains(btn) && label.contains(t.input));
check('order', JSON.stringify([label, btn, panel].map((n) => all.indexOf(n))) === JSON.stringify([label, btn, panel].map((n) => all.indexOf(n)).sort((a, b) => a - b)));
check('text_follows_the_row', t.node.children[1] === panel && t.node.children[0].contains(btn));
check('is_a_switch', t.input.attrs.role === 'switch' && t.input.attrs['aria-labelledby'] === title.id && Boolean(title.id), t.input.attrs);
check('hint_describes_it', all.find((n) => n.id === t.input.attrs['aria-describedby'])?.textContent === 'A hint.');
check('button_has_a_name', btn.attrs['aria-label'] === 'About: Some feature' && btn.type === 'button', btn.attrs);
check('closed_is_a_word', btn.attrs['aria-expanded'] === 'false' && btn.attrs['aria-controls'] === panel.id && panel.hidden, btn.attrs);

// the text
await click(btn);
check('opens', btn.attrs['aria-expanded'] === 'true' && !panel.hidden && panel.textContent.includes('What it doesIt does this.') && panel.textContent.includes('How to turn it offClick it.'), panel.textContent);
check('text_is_text', panel.textContent.includes('<b>Nothing</b>') && !panel.all().some((n) => n.tagName === 'B'));
check('opening_does_not_switch', calls.length === 0 && !t.input.checked);
let stops = 0;
const key = (name) => btn.fire('keydown', { key: name, preventDefault() { stops += 1; }, stopPropagation() { stops += 1; } });
key('Tab');
check('other_keys_pass', stops === 0 && btn.attrs['aria-expanded'] === 'true');
key('Escape');
check('esc_closes_it_and_goes_no_further', stops === 2 && btn.attrs['aria-expanded'] === 'false' && panel.hidden);
key('Escape');
check('a_second_esc_passes', stops === 2);

// the switch
answer = false;
t.input.focus();
check('the_click_is_stopped', await click(t.input));
check('no_means_no', JSON.stringify(calls) === '["ask"]' && !t.input.checked && document.activeElement === t.input, calls);
answer = true;
let release;
hold = new Promise((r) => { release = r; });
await click(t.input);
check('not_on_before_it_is', !t.input.checked && t.input.attrs['aria-busy'] === 'true' && !t.input.disabled);
await click(t.input);
check('busy_ignores_clicks', calls.length === 3, calls);
hold = null;
release();
await flush();
check('on', t.input.checked && !('aria-busy' in t.input.attrs) && calls.at(-1) === true, calls);
fail = new Error('No.');
await click(t.input);
check('failure_keeps_the_state', t.input.checked && calls.at(-1) === false && body.textContent.includes('No.'));
fail = null;
calls.length = 0;
await click(t.input);
check('off_never_asks', JSON.stringify(calls) === '[false]' && !t.input.checked, calls);
const mirror = featureToggle({ title: 'x', info, apply: async () => false });
await click(mirror.input);
check('shows_what_the_server_says', !mirror.input.checked);

// a row that is there already
const row = new El('label');
const wrapped = withInfo(row, 'Internet access', info);
check('wraps_a_row', wrapped.children[0].children[0] === row && wrapped.children[0].children[1].attrs['aria-label'] === 'About: Internet access');
const ids = [...t.node.all(), ...mirror.node.all(), ...wrapped.all()].map((n) => n.id).filter(Boolean);
check('ids_are_unique', new Set(ids).size === ids.length, ids);
console.log(JSON.stringify(results));
"""


class FeatureToggleTests(_Harness):
    SOURCE = SOURCE

    def test_all(self):
        self.check_all(23)


class EverySwitchTests(unittest.TestCase):
    """No switch without an information button, also none that is added later."""

    def sources(self):
        for path in sorted((WEB / "js").rglob("*.js")):
            yield path.relative_to(WEB / "js").as_posix(), strip_js_comments(path.read_text(encoding="utf-8"))

    def test_every_switch_has_one(self):
        found = {}
        for name, text in self.sources():
            switches = text.count("class: 'switch-track'")
            if switches:
                # (the switches that are built, the calls that give one a button; definitions do not count)
                buttons = len(re.findall(r"(?<!function )\b(?:withInfo|infoButton|infoIcon|infoTip)\(", text))
                found[name] = (switches, buttons)
        self.assertEqual(found, {
            "admin/common.js": (1, 1),              # toggle(), every switch of the admin pages (SPEC section 13)
            "feature-toggle.js": (1, 2),            # one in each of withInfo() and featureToggle()
            "info.js": (1, 1),                      # infoToggle(), the switches of Settings > Storage
            "views/teams-parts.js": (1, 2),         # one in each of withInfo() and switchRow()
            "views/brain.js": (1, 1), "views/resources.js": (4, 4), "views/routines.js": (1, 1),
            "views/secrets.js": (1, 1), "views/settings.js": (1, 1), "wizard.js": (2, 2),
            "code-switch.js": (1, 1)})           # the Heavy coding switch of the Code tab, with infoTip()

    def test_the_texts(self):
        text = (WEB / "js" / "switch-texts.js").read_text(encoding="utf-8")
        names = re.findall(r"^  (\w+): \{$", text, re.M)
        self.assertEqual(len(names), 15)           # three of them for Use GPU, built with featureToggle()
        used = " ".join(source for name, source in self.sources() if name != "switch-texts.js")
        for name in names:
            self.assertIn("SWITCH_INFO.%s" % name, used)
            entry = text[text.index("  %s: {" % name):]
            entry = entry[:entry.index("\n  },")]
            self.assertEqual(re.findall(r"^    (\w+):", entry, re.M), ["does", "changes", "off"], name)
            self.assertLessEqual(len(entry.split()), 75, name)
        words = re.sub(r"^//.*$", "", text, flags=re.M)
        for word in (r"\bVM\b", r"\bLima\b", r"\bsocket", r"gridctl", r"provision", r"/etc", r"sudo [a-z/]", r"\bbridge\b"):
            self.assertNotRegex(words, word)


del _Harness        # or its empty base class is collected here too

if __name__ == "__main__":
    unittest.main()
