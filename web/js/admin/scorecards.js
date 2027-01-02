// Settings > Model scorecards (SPEC section 13.5): an overview, and a tab for each model.

import { api, errorText, withQuery } from '../api.js';
import { h, ago, button, bytes, debounce, fullTime, icon, replace } from '../dom.js';
import { act, confirmDialog, openModal } from '../modal.js';
import { field, nextId } from '../forms.js';
import { scope } from '../store.js';
import { empty, loaded, page, toggle } from './common.js';
import { duration, money } from './recorder-model.js';

export const KINDS = [['coding', 'Coding'], ['writing', 'Writing to order'], ['instructions', 'Following instructions'], ['tools', 'Using tools']];
const FIT = { good: ['Good fit', 'badge-user'], ok: ['Works', 'badge-memory'], poor: ['Poor fit', 'badge-off'], unknown: ['Not tested', 'badge-pin'] };
const SVG = 'http://www.w3.org/2000/svg';

const svg = (tag, attrs, ...kids) => {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  node.append(...kids.filter(Boolean));
  return node;
};
const badge = ([text, cls]) => h('span', { class: ['badge', cls], text });

/** "82%, somewhere between 65% and 92%" */
export const share = (k) => (k && k.count ? `${k.percent}% (${k.right} of ${k.count} right, so between ${k.low}% and ${k.high}%)` : 'Not tested');

/** What a test costs, in words. price: {in, out} dollars per million tokens, or null. */
export function estimate({ questions, perQuestion, price }) {
  const tokens = questions * (perQuestion.in + perQuestion.out);
  const size = `about ${(Math.ceil(tokens / 1000) * 1000).toLocaleString('en-US')} tokens`;
  if (!price) return `${questions} questions, ${size}. If this model costs money, that is added to your bill.`;
  return `${questions} questions, ${size}, about ${money((questions * (perQuestion.in * price.in + perQuestion.out * price.out)) / 1e6)}.`;
}

/** The points of the history for one kind of work, or for all of them ("" = the mean), oldest first. */
export function historyPoints(tests, kind) {
  return tests.filter((t) => t.status === 'done').map((t) => {
    const parts = (kind ? [t.kinds[kind]] : Object.values(t.kinds)).filter((k) => k && k.count);
    if (!parts.length) return null;
    return { at: t.ended_at, percent: Math.round(parts.reduce((sum, k) => sum + (100 * k.right) / k.count, 0) / parts.length) };
  }).filter(Boolean).reverse();
}

/** A bar from 0 to 100 with the range the true value can be in. */
function bar(k) {
  return svg('svg', { class: 'score-bar', role: 'img', 'aria-label': share(k), height: 14 },
    svg('rect', { class: 'score-track', x: 0, y: 4, width: '100%', height: 6, rx: 3 }),
    k.count ? svg('rect', { class: 'score-fill', x: 0, y: 4, width: `${k.percent}%`, height: 6, rx: 3 }) : null,
    k.count ? svg('line', { class: 'score-range', x1: `${k.low}%`, x2: `${k.high}%`, y1: 7, y2: 7 }) : null,
    k.count ? svg('line', { class: 'score-range', x1: `${k.low}%`, x2: `${k.low}%`, y1: 2, y2: 12 }) : null,
    k.count ? svg('line', { class: 'score-range', x1: `${k.high}%`, x2: `${k.high}%`, y1: 2, y2: 12 }) : null);
}

/** One line over the tests. The point under the pointer, or chosen with the arrow keys, is written below. */
function chart(points) {
  const W = Math.max(280, Math.min(640, (window.innerWidth || 730) - 90)); // so that the words stay readable on a phone
  const H = 180;
  const L = 42;
  const R = 14;
  const x = (i) => (points.length === 1 ? (L + W - R) / 2 : L + (i * (W - L - R)) / (points.length - 1));
  const y = (p) => 12 + ((100 - p) * (H - 40)) / 100;
  const says = h('p', { class: 'hint', role: 'status' });
  const cross = svg('line', { class: 'score-cross', y1: 12, y2: H - 28 });
  const dots = points.map((p, i) => svg('circle', { class: 'score-dot', cx: x(i), cy: y(p.percent), r: 4 }));
  let at = points.length - 1;
  const pick = (i) => {
    at = Math.max(0, Math.min(points.length - 1, i));
    cross.setAttribute('x1', x(at));
    cross.setAttribute('x2', x(at));
    dots.forEach((dot, n) => dot.setAttribute('r', n === at ? 6 : 4));
    says.textContent = `${fullTime(points[at].at)}: ${points[at].percent}% right`;
  };
  const day = (p) => new Date(p.at).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  const text = (attrs, value) => svg('text', { class: 'score-axis', ...attrs }, document.createTextNode(value));
  const node = svg('svg', { class: 'score-chart', viewBox: `0 0 ${W} ${H}`, role: 'img', tabindex: 0, 'aria-label': `Share of right answers over ${points.length} tests, from ${points[0].percent}% to ${points[points.length - 1].percent}%. Use the arrow keys to read each one.` },
    ...[0, 50, 100].flatMap((p) => [svg('line', { class: 'score-grid', x1: L, x2: W - R, y1: y(p), y2: y(p) }), text({ x: L - 6, y: y(p) + 4, 'text-anchor': 'end' }, `${p}%`)]),
    cross, svg('polyline', { class: 'score-line', points: points.map((p, i) => `${x(i)},${y(p.percent)}`).join(' ') }), ...dots,
    points.length > 1 ? text({ x: L, y: H - 8 }, day(points[0])) : null, text({ x: points.length > 1 ? W - R : x(0), y: H - 8, 'text-anchor': points.length > 1 ? 'end' : 'middle' }, day(points[points.length - 1])));
  node.addEventListener('pointermove', (e) => {
    const box = node.getBoundingClientRect();
    const px = ((e.clientX - box.left) * W) / box.width;
    pick(points.length === 1 ? 0 : Math.round(((px - L) * (points.length - 1)) / (W - L - R)));
  });
  node.addEventListener('keydown', (e) => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (!step) return;
    e.preventDefault();
    pick(at + step);
  });
  pick(at);
  return h('div', { class: 'stack' }, node, says);
}

function history(tests) {
  const slot = h('div');
  const kind = h('select', null, [['', 'All kinds of work'], ...KINDS].map(([value, text]) => h('option', { value, text })));
  const show = () => {
    const points = historyPoints(tests, kind.value);
    replace(slot, points.length ? [chart(points), h('details', { class: 'advanced' }, h('summary', { text: 'As a table' }),
      h('table', { class: 'score-table' }, h('thead', null, h('tr', null, h('th', { text: 'Test' }), h('th', { text: 'Right' }))),
        h('tbody', null, points.map((p) => h('tr', null, h('td', { text: fullTime(p.at) }), h('td', { text: `${p.percent}%` }))))))] : empty('No finished test yet.'));
  };
  kind.addEventListener('change', show);
  show();
  return h('section', { class: 'card stack' }, h('h2', { text: 'History' }), field('Show', kind), slot);
}

function facts(last) {
  const f = last.facts || {};
  const rows = [
    ['Last tested', `${fullTime(last.ended_at)} (${last.rounds} ${last.rounds === 1 ? 'round' : 'rounds'})`],
    ['Speed', last.tokens_per_s ? `${last.tokens_per_s} tokens a second, ${duration(last.ms)} for an answer` : last.ms ? `${duration(last.ms)} for an answer` : 'Not known'],
    ['Tool calls in the right form', last.calls ? `${last.calls_right} of ${last.calls}` : 'Not tested'],
    ['Memory on this machine', f.memory ? `${bytes(f.memory)}${f.memory_gpu != null ? `, ${bytes(f.memory_gpu)} of it on the graphics card` : ''}` : 'Not known. Only a local Ollama server tells it.'],
    ['Context length', [f.context_now ? `${f.context_now.toLocaleString('en-US')} tokens loaded now` : '', f.context_max ? `${f.context_max.toLocaleString('en-US')} at most` : '', f.context_set ? `${f.context_set.toLocaleString('en-US')} set in Cybertron` : ''].filter(Boolean).join(', ') || 'Not known'],
    ['Used for the test', `${(last.tokens_in + last.tokens_out).toLocaleString('en-US')} tokens${last.cost != null ? `, ${money(last.cost)}` : ''}`],
  ];
  if (f.size_text) rows.push(['Model size', f.size_text]);
  return h('dl', { class: 'facts' }, rows.map(([name, value]) => h('div', null, h('dt', { text: name }), h('dd', { text: value }))));
}

function newTask(onSaved) {
  const name = h('input', { type: 'text', maxLength: 80, placeholder: 'Our product name' });
  const kind = h('select', null, KINDS.map(([value, text]) => h('option', { value, text })));
  const task = h('textarea', { rows: 5, maxLength: 8000 });
  const how = h('select', null, [['exact', 'is exactly'], ['contains', 'contains'], ['without', 'does not contain']].map(([value, text]) => h('option', { value, text })));
  const answer = h('input', { type: 'text', maxLength: 2000 });
  kind.value = 'instructions';
  const save = button('Save', { cls: 'primary' });
  const modal = openModal({
    title: 'A task of your own',
    body: h('div', { class: 'stack' }, field('Name', name), field('Kind of work', kind), field('What the model is asked', task), field('It is right when the answer', how),
      field('this text', answer, { hint: 'Capital letters, spaces and a full stop at the end do not count. Ask for a short answer, so that it can be compared.' })),
    actions: [button('Cancel', { cls: 'ghost', onClick: () => modal.close() }), save],
  });
  save.addEventListener('click', () => act(save, async () => {
    await api.post('/api/admin/scorecards/tasks', { name: name.value, kind: kind.value, task: task.value, how: how.value, answer: answer.value });
    modal.close();
    await onSaved();
  }));
  name.focus();
}

export function mountScorecards(container) {
  const live = scope();
  let alive = true;
  let data = null;
  let open = ''; // the tab: '' is the overview, otherwise the key of a model
  let turn = 0;
  const keyOf = (m) => `${m.provider_id}:${m.model}`;
  const panelId = nextId('score-panel');
  const tabs = h('div', { class: 'score-tabs', role: 'tablist', 'aria-label': 'Models' });
  const panel = h('div', { class: 'stack', role: 'tabpanel', id: panelId, tabindex: 0 });
  const active = h('div', { class: 'stack', role: 'status' });
  const slot = h('div', { class: 'stack' });

  async function start(model) {
    const rounds = h('select', null, [[1, 'Short'], [2, 'Normal'], [4, 'Thorough']].map(([value, text]) => h('option', { value: String(value), text })));
    const per = model.last && model.last.done ? { in: model.last.tokens_in / model.last.done, out: model.last.tokens_out / model.last.done } : data.guess;
    const says = h('p', { class: 'hint', role: 'status' });
    const show = () => {
      says.textContent = estimate({ questions: Number(rounds.value) * (data.per_round + data.tasks.length), perQuestion: per, price: model.price });
    };
    rounds.addEventListener('change', show);
    show();
    const go = button('Start', { cls: 'primary' });
    const modal = openModal({
      title: `Test ${model.model}?`,
      body: h('div', { class: 'stack' }, field('How long', rounds, { hint: 'More questions make the result more certain.' }), says,
        h('p', { class: 'hint', text: 'The test runs only while no program works, and you can stop it at any time.' })),
      actions: [button('Cancel', { cls: 'ghost', onClick: () => modal.close() }), go],
    });
    go.addEventListener('click', () => act(go, async () => {
      await api.post('/api/admin/scorecards/run', { provider_id: model.provider_id, model: model.model, rounds: Number(rounds.value) });
      modal.close();
      await read();
    }));
  }

  function another() {
    const provider = h('select', null, data.providers.map((p) => h('option', { value: String(p.id), text: p.name })));
    const model = h('input', { type: 'text', maxLength: 300, spellcheck: false, autocomplete: 'off' });
    const next = button('Continue', { cls: 'primary' });
    const modal = openModal({
      title: 'Test another model', body: h('div', { class: 'stack' }, field('Provider', provider), field('Name of the model', model, { hint: 'As the provider writes it.' })),
      actions: [button('Cancel', { cls: 'ghost', onClick: () => modal.close() }), next],
    });
    next.addEventListener('click', () => {
      if (!model.value.trim()) {
        model.focus();
        return;
      }
      modal.close();
      start({ provider_id: Number(provider.value), model: model.value.trim() });
    });
  }

  function drawActive() {
    replace(active, data.active.map((test) => {
      const stop = button('Stop', { cls: 'small', title: `Stop the test of ${test.model}`, onClick: () => act(stop, async () => {
        await api.post('/api/admin/scorecards/stop', { id: test.id });
        await read();
      }) });
      const text = test.waits || (test.status === 'running' ? `Question ${Math.min(test.done + 1, test.total)} of ${test.total}` : 'Waiting for its turn');
      return h('div', { class: 'score-active' }, h('div', null, h('p', { text: `Testing ${test.model}` }), h('p', { class: 'hint', text })), stop);
    }), data.warnings.map((w) => {
      const seen = button('Got it', { cls: 'small', onClick: () => act(seen, async () => {
        await api.post('/api/admin/scorecards/seen', { program_id: w.program_id });
        await read();
      }) });
      return h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: w.text }), w.program_id == null ? null : seen);
    }));
  }

  function overview() {
    const auto = toggle({
      title: 'Test new models by themselves',
      hint: 'When a program uses a model that has no score yet.',
      info: ['While this is on, Cybertron runs one short test for every model that a program uses and that was never tested. It waits until no program works.',
        'It changes nothing in your programs. A test uses tokens, which cost money with a paid provider.', 'To undo it, switch it off. A test that is running can be stopped above.'],
      value: data.auto,
      confirm: { title: 'Test new models by themselves?', message: `Each test asks ${data.per_round + data.tasks.length} questions. With a paid provider that costs money.` },
      save: async (on) => {
        await api.put('/api/admin/scorecards/settings', { auto: on });
      },
    });
    const best = (r) => {
      if (!r.best) return 'No model is tested yet';
      if (r.only) return `${r.best.model} (${r.best.percent}%), the only one tested`;
      return r.close.length ? `Too close to call: ${[r.best.model, ...r.close].join(', ')}` : `${r.best.model} (${r.best.percent}%)`;
    };
    return [
      h('section', { class: 'card stack' }, h('div', null, h('h2', { text: 'Best model for each role' }), h('p', { class: 'hint', text: 'Among the models you have tested.' })),
        h('dl', { class: 'facts' }, data.roles.map((r) => h('div', null, h('dt', { text: r.title }), h('dd', { text: best(r) }))))),
      h('section', { class: 'card stack' }, h('div', null, h('h2', { text: 'Your programs' }), h('p', { class: 'hint', text: 'Does the model of each program fit its role? The kind of role is taken from what you wrote as its role.' })),
        data.team.length ? h('ul', { class: 'dev-list' }, data.team.map((p) => h('li', { class: 'dev-item' }, h('div', { class: 'dev-words' }, h('p', { class: 'dev-name', text: p.name }),
          h('p', { class: 'hint', text: `${p.role_title}, ${p.model}` }), h('p', { text: p.fit.text })), badge(FIT[p.fit.label])))) : empty('No programs yet.')),
      h('section', { class: 'card stack' }, h('div', { class: 'section-head' }, h('div', null, h('h2', { text: 'Your own tasks' }), h('p', { class: 'hint', text: 'Questions from your work, with an answer that can be checked. They are added to every new test.' })),
        button('Add a task', { icon: 'plus', onClick: () => newTask(read) })),
      data.tasks.length ? h('ul', { class: 'dev-list' }, data.tasks.map((t) => {
        const remove = button('Delete', { cls: 'ghost danger small', title: `Delete ${t.name}`, onClick: async () => {
          if (!(await confirmDialog({ title: `Delete "${t.name}"?`, message: 'Results that are stored stay as they are.', confirmLabel: 'Delete', danger: true }))) return;
          await act(remove, () => api.del(`/api/admin/scorecards/tasks/${t.id}`));
          await read();
        } });
        return h('li', { class: 'dev-item' }, h('div', { class: 'dev-words' }, h('p', { class: 'dev-name', text: t.name }), h('p', { class: 'hint', text: t.task.slice(0, 200) })), remove);
      })) : empty('None yet.')),
      h('section', { class: 'card stack' }, auto.node),
    ];
  }

  async function modelTab(model, mine) {
    const more = await api.get(withQuery('/api/admin/scorecards/model', { provider_id: model.provider_id, model: model.model }));
    if (!alive || mine !== turn) return null;
    const last = model.last;
    const busy = data.active.some((t) => keyOf(t) === keyOf(model));
    const head = h('section', { class: 'card stack' }, h('div', { class: 'section-head' },
      h('div', null, h('h2', { text: model.model }), h('p', { class: 'hint', text: `${model.provider}. ${model.used_by.length ? `Used by ${model.used_by.join(', ')}.` : 'No program uses it.'}` })),
      button(last ? 'Test again' : 'Test', { icon: 'play', cls: 'primary', disabled: busy, onClick: () => start(model) })), last ? facts(last) : empty('Not tested yet.'));
    const failed = more.tests[0] && more.tests[0].status !== 'done' ? h('p', { class: 'hint', text: `The newest test did not finish: ${more.tests[0].error}` }) : null;
    if (!last) return [head, failed];
    return [head, failed,
      h('section', { class: 'card stack' }, h('div', null, h('h2', { text: 'Kinds of work' }), h('p', { class: 'hint', text: 'The thin line shows where the true value can be. It gets shorter with a longer test.' })),
        KINDS.map(([kind, text]) => h('div', { class: 'score-kind' }, h('p', { text }), bar(last.kinds[kind]), h('p', { class: 'hint', text: share(last.kinds[kind]) }))),
        last.not_judged ? h('p', { class: 'hint', text: `${last.not_judged} answers could not be judged and do not count.` }) : null),
      h('section', { class: 'card stack' }, h('h2', { text: 'Roles' }), h('ul', { class: 'dev-list' }, more.fit.map((f) => h('li', { class: 'dev-item' }, h('div', { class: 'dev-words' }, h('p', { class: 'dev-name', text: `${f.title}${f.percent != null ? `: ${f.percent}%` : ''}` }), h('p', { class: 'hint', text: f.text })), badge(FIT[f.label]))))),
      history(more.tests),
      h('section', { class: 'card stack' }, h('details', { class: 'advanced' }, h('summary', { text: 'All answers of the last test' }), h('ul', { class: 'score-answers' }, more.last.results.map((r) => h('li', null,
        h('p', null, badge(r.ok == null ? ['Not judged', 'badge-pin'] : r.ok ? ['Right', 'badge-user'] : ['Wrong', 'badge-off']), h('span', { text: ` ${r.title}${r.own ? ' (your task)' : ''}` })), h('pre', { class: 'score-said', text: r.said || '(no text)' })))))),
    ];
  }

  function drawTabs() {
    const items = [['', 'Overview'], ...data.models.map((m) => [keyOf(m), m.model])];
    if (!items.some(([key]) => key === open)) open = '';
    const focused = tabs.contains(document.activeElement);
    const at = tabs.scrollLeft;
    replace(tabs, items.map(([key, text]) => h('button', { type: 'button', role: 'tab', class: ['score-tab', key === open ? 'is-open' : ''], 'aria-selected': String(key === open), 'aria-controls': panelId, tabindex: key === open ? 0 : -1, title: text, onClick: () => select(key) }, h('span', { class: 'score-tab-name', text }))));
    tabs.scrollLeft = at;
    if (focused) tabs.querySelector('[aria-selected="true"]').focus();
  }
  tabs.addEventListener('keydown', (e) => {
    const keys = ['', ...data.models.map(keyOf)];
    const at = { ArrowLeft: keys.indexOf(open) - 1, ArrowRight: keys.indexOf(open) + 1, Home: 0, End: keys.length - 1 }[e.key];
    if (at === undefined) return;
    e.preventDefault();
    select(keys[(at + keys.length) % keys.length]);
  });
  async function select(key) {
    open = key;
    drawTabs();
    tabs.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    if (key) replace(panel, h('p', { class: 'hint', role: 'status', text: 'Reading…' })); // never the last model under the new name
    try {
      await drawPanel();
    } catch (err) {
      if (alive && open === key) replace(panel, h('div', { class: 'callout callout-warn' }, icon('warn'), h('div', null, h('p', { text: errorText(err) }), button('Try again', { cls: 'small', onClick: () => select(key) }))));
    }
  }
  async function drawPanel() {
    const mine = ++turn;
    const model = data.models.find((m) => keyOf(m) === open);
    const nodes = model ? await modelTab(model, mine) : overview();
    if (nodes && alive && mine === turn) replace(panel, nodes);
  }
  let shown = '';
  async function read() {
    const got = await api.get('/api/admin/scorecards');
    if (!alive) return got;
    data = got;
    drawActive();
    drawTabs();
    // While a test runs only its line changes: what the user reads below stays as it is.
    const key = JSON.stringify([got.models, got.tasks, got.team, got.auto, got.active.map((t) => t.id)]);
    if (key !== shown) {
      shown = key;
      await drawPanel();
    }
    return got;
  }
  replace(container, page('Model scorecards', 'Short tests of your own models, with answers that can be checked. No AI grades another one.', slot));
  loaded(slot, read, () => [active, h('div', { class: 'score-head' }, tabs, button('Test another model', { icon: 'plus', cls: 'small', onClick: another })), panel], () => alive);
  live.on('admin.scorecards', debounce(() => alive && read().catch(() => {}), 400));
  return {
    destroy() {
      alive = false;
      live.dispose();
      replace(container);
    },
  };
}
