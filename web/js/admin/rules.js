// Settings > Rules (SPEC section 13.4): write a rule, see what it enforces before it is saved, try it out.

import { api } from '../api.js';
import { h, button, icon, replace, debounce } from '../dom.js';
import { act, confirmDialog, openModal } from '../modal.js';
import { field, nextId } from '../forms.js';
import { getProgram, programList, scope } from '../store.js';
import { empty, infoButton, keepPlace, loaded, page, resultLine, toggle } from './common.js';

const EXAMPLES = ['Never delete anything outside Projects', 'Ask me before anything costs over $5', 'Never run sudo', 'Ask me before visiting any site except example.com',
  'Never work between 22:00 and 6:00'];

// What the Test button can try: [tool, label, name of the field, placeholder].
const SAMPLES = [
  ['shell_exec', 'Run a command', 'command', 'rm -rf ~/Documents/old'],
  ['file_write', 'Write a file', 'path', '~/Documents/note.txt'],
  ['file_read', 'Read a file', 'path', '~/Documents/note.txt'],
  ['browser_navigate', 'Open a website', 'url', 'https://example.com'],
  ['desktop_type', 'Type on the desktop', 'text', 'hello'],
  ['team_send', 'Message another program', 'message', 'hello'],
  ['model_call', 'Spend money in one run (dollars)', 'dollars', '6'],
];

export function badgeOf(rule) {
  if (rule.broken) return ['Cannot be read', 'badge-off'];
  if (rule.guidance) return ['Guidance only', 'badge-pin'];
  return rule.unsure === 'go' && ['files', 'commands', 'sites'].includes(rule.kind) ? ['Enforced, with gaps', 'badge-memory'] : ['Enforced', 'badge-user'];
}

const who = (rule) => (rule.program_ids == null ? 'All programs' : rule.program_ids.map((id) => getProgram(id)?.name).filter(Boolean).join(', ') || 'No program');

function previewNode(rule, hint = '') {
  const [text, cls] = badgeOf(rule);
  return h('div', { class: ['rule-preview', rule.guidance || rule.broken ? 'is-soft' : ''] },
    h('p', { class: 'rule-preview-head' }, h('span', { class: ['badge', cls], text }), h('span', { class: 'hint', text: 'What Cybertron will do' })),
    h('ul', null, rule.preview.map((line) => h('li', { text: line }))), hint ? h('p', { class: 'rule-hint', text: hint }) : null);
}

/** The form for trying a rule (or all rules) against a sample action. rule(): what to send, or null for all saved rules. */
function tester(rule = null) {
  const program = h('select', null, programList().map((p) => h('option', { value: String(p.id), text: p.name })));
  const kind = h('select', null, SAMPLES.map(([id, label]) => h('option', { value: id, text: label })));
  const value = h('input', { type: 'text', spellcheck: false, autocomplete: 'off', class: 'mono', 'aria-label': 'The sample action' });
  const result = h('div');
  const sample = () => SAMPLES.find(([id]) => id === kind.value);
  const show = () => {
    value.placeholder = sample()[3];
    replace(result);
  };
  kind.addEventListener('change', show);
  show();
  const run = button('Test', { icon: 'bolt', cls: 'warn', type: 'submit' });
  const form = h('form', { class: 'stack' },
    h('div', { class: 'rule-test' }, programList().length > 1 ? field('Program', program) : null, field('Sample action', kind), field('With', value)),
    h('div', { class: 'form-actions' }, h('p', { class: 'hint rule-grow', text: 'Nothing is really done.' }), run), result);
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    act(run, async () => {
      const [tool, , name, example] = sample();
      const text = value.value.trim() || example;
      value.value = text;
      const args = { [name]: tool === 'model_call' ? Number(text.replace('$', '')) : text };
      const body = { program_id: program.value ? Number(program.value) : null, tool, args };
      if (rule) body.rule = rule();
      const answer = await api.post('/api/admin/rules/test', body);
      replace(result, resultLine(answer.action === 'go' ? 'ok' : answer.action === 'ask' ? 'warn' : 'error', answer.title, answer.text));
    });
  });
  return form;
}

/** Add or change a rule. Resolves when the dialog is closed. */
function editor(rule, onSaved) {
  const text = h('textarea', { rows: 2, maxLength: 300, value: rule?.text || '', placeholder: EXAMPLES[0] });
  const everyone = h('input', { type: 'checkbox', id: nextId('rule-all'), checked: !rule || rule.program_ids == null });
  const picks = programList().map((p) => {
    const input = h('input', { type: 'checkbox', id: nextId('rule-program'), checked: Boolean(rule?.program_ids?.includes(p.id)) });
    return { id: p.id, input, node: h('label', { class: 'rule-check', for: input.id }, input, h('span', { text: p.name })) };
  });
  const pickBox = h('div', { class: 'rule-picks' }, picks.map((p) => p.node));
  const unsure = h('input', { type: 'checkbox', id: nextId('rule-unsure'), checked: rule?.unsure !== 'go' });
  const unsureInfo = infoButton('Ask me when Cybertron cannot tell', [
    'Some commands can do anything, for example a script. Cybertron cannot know beforehand whether they break your rule.',
    'With this on you are asked each time. That is the safe choice. With it off such commands run without a question, and the rule has gaps.',
  ]);
  const unsureRow = h('div', { class: 'stack' }, h('div', { class: 'rule-unsure' },
    h('label', { class: 'rule-check', for: unsure.id }, unsure, h('span', { text: 'Ask me when Cybertron cannot tell what a command does' })), unsureInfo.button), unsureInfo.panel);
  const shown = h('div', { role: 'status' });
  const values = () => ({ text: text.value, unsure: unsure.checked ? 'ask' : 'go', program_ids: everyone.checked ? null : picks.filter((p) => p.input.checked).map((p) => p.id) });
  let turn = 0;
  let seen = '';
  const save = button(rule ? 'Save' : 'Add rule', { cls: 'primary', disabled: true });
  async function look() {
    const mine = ++turn;
    if (!text.value.trim()) {
      replace(shown, h('p', { class: 'hint', text: 'Below the sentence you will see exactly what Cybertron enforces.' }));
      save.disabled = true;
      return;
    }
    try {
      const sent = { text: text.value, unsure: unsure.checked ? 'ask' : 'go' };
      const data = await api.post('/api/admin/rules/preview', sent);
      if (mine !== turn) return;
      seen = sent.text;
      unsureRow.hidden = !['files', 'commands', 'sites'].includes(data.rule.kind);
      replace(shown, previewNode(data.rule, data.hint));
      save.disabled = false;
    } catch (err) {
      if (mine !== turn) return;
      replace(shown, resultLine('error', 'This cannot be shown', err.message));
      save.disabled = true;
    }
  }
  const later = debounce(look, 250);
  text.addEventListener('input', () => {
    save.disabled = true; // until its preview is on the screen
    later();
  });
  unsure.addEventListener('change', look);
  const applyEveryone = () => {
    pickBox.hidden = everyone.checked;
  };
  everyone.addEventListener('change', applyEveryone);
  applyEveryone();
  const examples = rule ? null : h('div', { class: 'rule-examples' }, h('span', { class: 'hint', text: 'Examples:' }),
    EXAMPLES.map((line) => button(line, { cls: 'linkish', onClick: () => { text.value = line; look(); text.focus(); } })));
  const cancel = button('Cancel', { cls: 'ghost', onClick: () => modal.close() });
  const modal = openModal({
    title: rule ? 'Change the rule' : 'New rule',
    body: h('div', { class: 'stack' }, field('Your rule, in your own words', text), examples, shown, unsureRow,
      h('div', { class: 'stack rule-who' }, h('label', { class: 'rule-check', for: everyone.id }, everyone, h('span', { text: 'For all programs, also new ones' })), pickBox),
      h('details', { class: 'advanced' }, h('summary', { text: 'Try it before saving' }), tester(() => ({ text: text.value, unsure: unsure.checked ? 'ask' : 'go' })))),
    actions: [cancel, save],
  });
  save.addEventListener('click', () => act(save, async () => {
    if (seen !== text.value) return;
    const data = rule ? await api.put(`/api/admin/rules/${rule.id}`, values()) : await api.post('/api/admin/rules', values());
    modal.close();
    onSaved(data.rule);
  }));
  look();
  text.focus();
}

export function mountRules(container) {
  const live = scope();
  let alive = true;
  const list = h('ul', { class: 'rule-list' });
  const none = empty('No rules yet. Add one in your own words, such as "Never delete anything outside Projects".');
  const builtIn = h('ul', { class: 'rule-list' });
  const aiSlot = h('div');

  function row(rule) {
    const [text, cls] = badgeOf(rule);
    const sw = toggle({
      title: rule.text,
      hint: rule.enabled ? who(rule) : `${who(rule)}. Switched off.`,
      info: [rule.guidance ? 'While this is on, programs are told this sentence. Cybertron has no exact check for it, so a program could ignore it.'
        : 'While this is on, Cybertron checks every step of these programs against the lines below, before the step happens. A program cannot talk its way around that.',
      'To undo it, switch it off. Steps are then no longer checked against it, and the rule stays here.'],
      value: rule.enabled,
      confirm: { title: 'Turn on this rule?', message: rule.text, detail: rule.preview.join(' ') },
      save: async (on) => {
        await api.put(`/api/admin/rules/${rule.id}`, { enabled: on });
        await read();
      },
    });
    const test = h('details', { class: 'advanced' }, h('summary', { text: 'Test this rule' }));
    test.addEventListener('toggle', () => {
      if (test.open && test.children.length === 1) test.append(tester(() => ({ text: rule.text, unsure: rule.unsure })));
    });
    const remove = button('Delete', { icon: 'trash', cls: 'ghost danger small', title: `Delete the rule: ${rule.text}`, onClick: async () => {
      if (!(await confirmDialog({ title: 'Delete this rule?', message: rule.text, confirmLabel: 'Delete', danger: true }))) return;
      await act(remove, () => api.del(`/api/admin/rules/${rule.id}`));
      await read();
    } });
    return h('li', { class: ['rule-item', rule.enabled ? '' : 'is-off'], 'data-key': rule.id }, sw.node, h('p', { class: 'rule-tags' }, h('span', { class: ['badge', cls], text })),
      h('ul', { class: 'rule-lines' }, rule.preview.map((line) => h('li', { text: line }))),
      rule.broken ? null : test,
      h('div', { class: 'form-actions' }, button('Edit', { icon: 'edit', cls: 'small', title: `Edit the rule: ${rule.text}`, onClick: () => editor(rule, read) }), remove));
  }

  let turn = 0;
  async function read() {
    const mine = ++turn;
    const data = await api.get('/api/admin/rules');
    if (!alive || mine !== turn) return data;
    keepPlace(list, () => replace(list, data.rules.map(row)));
    none.hidden = data.rules.length > 0;
    ai?.set(data.ai);
    return data;
  }
  let ai = null;
  const slot = h('div', { class: 'stack' });
  const add = button('Add a rule', { icon: 'plus', cls: 'primary', onClick: () => editor(null, read) });
  replace(container, page('Rules', 'Write in plain words what programs may not do. Cybertron turns it into a fixed check that no program can talk its way around.',
    h('section', { class: 'card stack' }, h('div', { class: 'section-head' }, h('div', null, h('h2', { text: 'Your rules' }),
      h('p', { class: 'hint', text: 'A rule marked "Guidance only" is told to programs, but nothing stops a program that ignores it.' }),
      h('p', { class: 'hint', text: 'Your rules count in the chat and for the coding agent in the Code tab.' })), add), slot),
    h('section', { class: 'card stack' }, h('h2', { text: 'Always on' }), h('p', { class: 'hint', text: 'These protect you whatever you write above. They cannot be changed or deleted.' }), builtIn),
    h('section', { class: 'card stack' }, h('h2', { text: 'Extra check by an AI' }), aiSlot),
    h('section', { class: 'card stack' }, h('div', null, h('h2', { text: 'Try an action' }), h('p', { class: 'hint', text: 'What all your rules together would do.' })), tester())));
  loaded(slot, read, (data) => {
    replace(builtIn, data.built_in.map((rule) => h('li', { class: 'rule-item' }, h('div', { class: 'rule-built' }, icon('shield'),
      h('div', null, h('p', { class: 'rule-text', text: rule.title }), h('p', { class: 'hint', text: rule.text }))))));
    ai = toggle({
      title: 'Also ask an AI whether you wanted this',
      hint: 'After your rules, a model compares each risky action with what you asked for. When it has doubts, you are asked.',
      info: [
        'This is an extra layer only. It can add a question. It can never allow anything that a rule stops, and a clever text can fool it.',
        'It makes one more model call for each command, file change, or typed text, so programs get slower and cost more. Your request and the action go to the AI provider of the program.',
        'To undo it, switch it off. Your rules work the same without it.',
      ],
      value: data.ai,
      confirm: { title: 'Turn on the extra AI check?', message: 'Each risky action of a program will first be shown to its AI model. That takes time and costs tokens.' },
      save: (on) => api.put('/api/admin/rules/settings', { ai: on }),
    });
    replace(aiSlot, ai.node);
    return [list, none];
  }, () => alive);
  live.on('admin.rules', debounce(() => {
    // Not while the user tries something out in the list. Rules change only when the user changes them.
    if (alive && !Array.from(list.querySelectorAll('details')).some((d) => d.open)) read().catch(() => {});
  }, 300));
  return {
    destroy() {
      alive = false;
      live.dispose();
      replace(container);
    },
  };
}
