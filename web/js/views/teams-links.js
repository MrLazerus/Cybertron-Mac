// Teams > Who can talk: open links, rules as sentences, what the user has confirmed, and "Check a pair".

import { api, errorText } from '../api.js';
import { add, h, button, icon, replace, clockTime, fullTime } from '../dom.js';
import { field } from '../forms.js';
import { programList } from '../store.js';
import { SENDABLE, flatTree, kindLabel, kindWords, linkPairs, neighbour, passKey, ruleSentence, sideOf, sideValue, unitPath, unitTree } from '../teams-model.js';
import { changeDialog, confirmationCard, confirmationKey, emptyNote, patchList, section, setText, switchRow } from './teams-parts.js';

const CUT_NOTE = 'This stops messages, also when others pass them on. It does not stop shared files or ports, or what you pass on yourself.';
const FILTER_FROM = 12; // so many links get a filter box

const option = (value, text) => h('option', { value, text });
const programOptions = () => programList().map((p) => option(sideValue({ kind: 'program', id: p.id }), p.name));

/** A list of units and programs; sides are {kind, id}. */
function sideSelect(ctx, side = null) {
  const { units } = ctx.data;
  const select = h('select', null, option('', 'Choose'),
    units.length ? h('optgroup', { label: 'Units' }, flatTree(unitTree(units)).map((n) => option(sideValue({ kind: 'unit', id: n.unit.id }), unitPath(units, n.unit.id)))) : null,
    h('optgroup', { label: 'Programs' }, programOptions()));
  select.value = sideValue(side);
  return select;
}

/** Cut everything between two sides, in both directions. */
function cutDialog(ctx, from = null, to = null) {
  const one = sideSelect(ctx, from);
  const two = sideSelect(ctx, to);
  const fixed = Boolean(from && to);
  const dialog = changeDialog(ctx, {
    title: fixed ? `Cut the link between ${ctx.nameOf(from)} and ${ctx.nameOf(to)}` : 'Cut a link',
    confirmLabel: 'Cut link',
    danger: true,
    note: CUT_NOTE,
    body: fixed ? null : h('div', { class: 'form-grid' }, field('Between', one), field('And', two)),
    changes: () => {
      const a = from && to ? from : sideOf(one.value);
      const b = from && to ? to : sideOf(two.value);
      return a && b && sideValue(a) !== sideValue(b) ? [{ op: 'cut', from: a, to: b }] : null;
    },
  });
  for (const select of [one, two]) select.addEventListener('change', dialog.refresh);
  if (!fixed) one.focus();
}

const KIND_INFO = {
  note: 'Information. No answer comes back, and a note starts no run.',
  question: 'The other program looks things up and answers. It cannot change anything for a question.',
  task: 'The other program does work, with all the tools it has. Allow this only where one may direct the other.',
};

function ruleDialog(ctx) {
  const from = sideSelect(ctx);
  const to = sideSelect(ctx);
  const effect = h('select', null, option('allow', 'may send'), option('deny', 'may not send'));
  const kinds = new Map(SENDABLE.map((kind) => [kind, h('input', { type: 'checkbox', checked: kind !== 'task' })]));
  const everything = h('input', { type: 'checkbox', checked: true });
  const kindBox = h('fieldset', { class: 'talk-kinds' }, h('legend', { class: 'label', text: 'What' }),
    [...kinds].map(([kind, input]) => switchRow(input, { box: true, title: `${kindLabel(kind)}s`, info: KIND_INFO[kind] })));
  const allBox = switchRow(everything, { box: true, title: 'Everything', info: 'Also replies, and kinds of messages that a later version may add.' });
  const shape = () => {
    allBox.hidden = effect.value !== 'deny';
    kindBox.hidden = effect.value === 'deny' && everything.checked;
  };
  const dialog = changeDialog(ctx, {
    title: 'Add rule',
    confirmLabel: 'Add rule',
    body: h('div', { class: 'stack' }, h('div', { class: 'form-grid three' }, field('From', from), field('Rule', effect), field('To', to)), allBox, kindBox,
      h('p', { class: 'hint', text: 'A rule works in one direction. Where one rule allows and another forbids, the one that forbids wins.' })),
    changes: () => {
      const a = sideOf(from.value);
      const b = sideOf(to.value);
      if (!a || !b || (a.kind === 'program' && sideValue(a) === sideValue(b))) return null;
      const rule = { op: 'rule.add', effect: effect.value, from: a, to: b };
      if (effect.value === 'deny' && everything.checked) return [rule];
      const chosen = SENDABLE.filter((k) => kinds.get(k).checked);
      return chosen.length ? [{ ...rule, kinds: chosen }] : null;
    },
  });
  shape();
  for (const input of [from, to, effect, everything, ...kinds.values()]) {
    input.addEventListener('change', () => {
      shape();
      dialog.refresh();
    });
  }
  from.focus();
}

export function mountTeamLinks(container, ctx) {
  let dead = false;
  let links = null; // of GET /api/teams/links
  let linkAsk = 0;
  let pairAsk = 0;

  // --- what waits for the user ---
  const open = h('ul', { class: 'team-list' });
  const openEntries = new Map();
  const openSection = section('Waiting for your confirmation', { hint: 'Nothing is sent over these until you confirm.' }, open);

  // --- open links ---
  const filter = h('input', { type: 'search', placeholder: 'Filter by program', 'aria-label': 'Filter links by program' });
  const list = h('ul', { class: 'team-list' });
  const listEntries = new Map();
  const listNote = emptyNote('');
  const linksTitle = section('Open links', {
    hint: 'Who can write to whom now, from units and rules together.',
    action: button('Cut a link', { icon: 'close', cls: 'small danger', onClick: () => cutDialog(ctx) }),
  }, filter, listNote, list);

  // --- rules ---
  const rules = h('ul', { class: 'team-list' });
  const ruleEntries = new Map();
  const rulesNote = emptyNote('No rules of your own. Units alone decide.');
  const addRuleBtn = button('Add rule', { icon: 'plus', cls: 'small', onClick: () => ruleDialog(ctx) });
  const rulesSection = section('Rules', { hint: 'Your own exceptions to what the units allow.', action: addRuleBtn }, rulesNote, rules);

  // --- confirmed ---
  const given = h('ul', { class: 'team-list' });
  const givenEntries = new Map();
  const givenSection = section('Confirmed by you', { hint: 'Links between programs with different access, and passes for text that is passed on.' }, given);
  givenSection.tabIndex = -1;

  // --- check a pair ---
  const from = h('select');
  const to = h('select');
  const answers = h('div', { class: 'talk-answers', role: 'status' });
  const checkSection = section('Check a pair', { hint: 'May this program write to that one, and why?' },
    h('div', { class: 'form-grid' }, field('From', from), field('To', to)), answers);

  add(container, h('div', { class: 'team-page' }, openSection, linksTitle, rulesSection, givenSection, checkSection));

  function focusIn(entries, key, fallback) {
    const entry = key == null ? null : entries.get(key);
    (entry ? entry.node.querySelector('button') : fallback)?.focus();
  }

  function linkRow(first) {
    const text = h('div', { class: 'talk-text' });
    const cut = button('Cut link', { cls: 'ghost small danger' });
    let ids = first.ids;
    let drawn = '';
    cut.addEventListener('click', () => cutDialog(ctx, { kind: 'program', id: ids[0] }, { kind: 'program', id: ids[1] }));
    return {
      node: h('li', { class: 'talk-row' }, text, cut),
      patch(pair) {
        ids = pair.ids;
        const key = pair.lines.join('\n');
        if (key === drawn) return;
        drawn = key;
        replace(text, pair.lines.map((line) => h('span', { text: line })));
        cut.setAttribute('aria-label', `Cut the link between ${ctx.programName(ids[0])} and ${ctx.programName(ids[1])}`);
      },
    };
  }

  function ruleRow(first) {
    const text = h('span', { class: 'talk-text' });
    const note = h('span', { class: 'badge badge-off', text: 'Cannot be read', hidden: true });
    const remove = button('Delete', { icon: 'trash', cls: 'ghost small' });
    remove.addEventListener('click', () => {
      const next = neighbour(ctx.data.rules.map((r) => r.id), first.id);
      changeDialog(ctx, {
        title: 'Delete rule', confirmLabel: 'Delete rule', danger: true, note: `${text.textContent}.`,
        changes: () => [{ op: 'rule.delete', id: first.id }], onSaved: () => focusIn(ruleEntries, next, addRuleBtn),
      });
    });
    return {
      node: h('li', { class: ['talk-row', first.effect === 'deny' ? 'is-deny' : 'is-allow'] }, text, note, remove),
      patch(rule) {
        setText(text, ruleSentence(rule, ctx.nameOf));
        note.hidden = rule.readable;
        remove.setAttribute('aria-label', `Delete the rule: ${text.textContent}`);
      },
    };
  }

  const givenKey = (item) => `${item.type}-${item.type === 'pass' ? passKey(item) : item.program_ids.join('-')}`;
  function givenRow(first) {
    const text = h('span', { class: 'talk-text' });
    const back = button('Take back', { icon: 'reset', cls: 'ghost small' });
    back.addEventListener('click', () => {
      const next = neighbour(ctx.data.confirmations.given.map(givenKey), givenKey(first));
      const ids = { program_ids: first.program_ids };
      changeDialog(ctx, {
        title: first.type === 'pass' ? 'Take the pass back' : 'Take the confirmation back',
        confirmLabel: 'Take back', danger: true,
        changes: () => [first.type === 'pass' ? { op: 'pass.revoke', ...ids, carrier_id: first.carrier_id } : { op: 'confirmation.revoke', ...ids }],
        onSaved: () => focusIn(givenEntries, next, addRuleBtn),
      });
    });
    let drawn = '';
    return {
      node: h('li', { class: 'talk-row' }, text, back),
      patch(item) {
        const key = JSON.stringify(item);
        if (key === drawn) return;
        drawn = key;
        const names = item.names.join(' and ');
        const line = item.type === 'pass' ? `${item.carrier_name} may pass text between ${names}` : `${names} may write to each other`;
        replace(text, h('span', { text: line }), h('span', { class: 'muted small', title: fullTime(item.confirmed_at), text: `Since ${clockTime(item.confirmed_at)}` }),
          item.valid ? null : h('span', { class: 'team-warn small', text: 'Does not count at the moment, because a setting has changed since.' }));
        back.setAttribute('aria-label', `Take back: ${line}`);
      },
    };
  }

  function renderLinks() {
    if (!links) {
      setText(listNote, 'Loading…');
      return;
    }
    const pairs = linkPairs(links, ctx.programName);
    const query = filter.value.trim().toLowerCase();
    filter.hidden = pairs.length < FILTER_FROM && !query;
    const shown = query ? pairs.filter((p) => p.lines.join(' ').toLowerCase().includes(query)) : pairs;
    const inside = list.contains(document.activeElement);
    patchList(list, listEntries, shown, (p) => p.key, linkRow);
    // The row with the focus is gone, because its link was cut.
    if (inside && !list.contains(document.activeElement)) (list.querySelector('button') || addRuleBtn).focus();
    listNote.hidden = shown.length > 0;
    setText(listNote, pairs.length ? 'No link fits the filter.' : ctx.data.problem ? 'Every link is closed until what cannot be read is settled under "Needs you".' : 'Nobody can write to anybody yet. Put programs in a unit, or add a rule.');
  }

  async function loadLinks() {
    linkAsk += 1;
    const mine = linkAsk;
    try {
      const res = await api.get('/api/teams/links');
      if (dead || mine !== linkAsk) return;
      links = res.links;
      renderLinks();
    } catch (err) {
      if (!dead && mine === linkAsk && !links) setText(listNote, errorText(err));
    }
  }

  async function check() {
    const a = sideOf(from.value);
    const b = sideOf(to.value);
    pairAsk += 1;
    const mine = pairAsk;
    if (!a || !b) {
      replace(answers);
      return;
    }
    try {
      const res = await api.get(`/api/teams/links?from=${a.id}&to=${b.id}`);
      if (dead || mine !== pairAsk) return;
      replace(answers, res.answers.map((answer) => h('div', { class: 'talk-answer' }, h('span', { text: `${kindLabel(answer.kind)}` }),
        h('strong', { class: answer.ok ? 'ok-text' : 'error-text', text: answer.ok ? 'Yes' : 'No' }),
        h('span', { class: 'muted', text: answer.origin_id ? `${answer.text} It has read text from ${ctx.programName(answer.origin_id)}.` : answer.text }))),
      res.enabled ? null : h('p', { class: 'hint', text: 'Messages are switched off. This is what would count with them on.' }));
    } catch (err) {
      if (!dead && mine === pairAsk) replace(answers, h('p', { class: 'error-text', text: errorText(err) }));
    }
  }

  let programsShown = '';
  function fillPrograms() {
    const key = programList().map((p) => `${p.id} ${p.name}`).join('\n');
    if (key === programsShown) return;
    programsShown = key;
    for (const select of [from, to]) {
      const { value } = select;
      replace(select, option('', 'Choose a program'), programOptions());
      select.value = value;
      if (select.selectedIndex < 0) select.value = '';
    }
  }

  function draw() {
    const { data } = ctx;
    patchList(open, openEntries, data.confirmations.open, confirmationKey, (item) => confirmationCard(ctx, item, () => addRuleBtn));
    openSection.hidden = !data.confirmations.open.length;
    patchList(rules, ruleEntries, data.rules, (r) => r.id, ruleRow);
    rulesNote.hidden = data.rules.length > 0;
    patchList(given, givenEntries, data.confirmations.given, givenKey, givenRow);
    givenSection.hidden = !data.confirmations.given.length;
    fillPrograms();
    renderLinks();
  }

  filter.addEventListener('input', renderLinks);
  for (const select of [from, to]) select.addEventListener('change', check);
  draw();
  loadLinks();
  let seen = ctx.data;

  return {
    update() {
      draw();
      // Only after a load, not for every change of a status.
      if (ctx.data === seen) return;
      seen = ctx.data;
      loadLinks();
      check();
    },
    setRoute() {},
    destroy() {
      dead = true;
    },
  };
}
