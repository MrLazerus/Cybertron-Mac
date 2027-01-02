// Teams > Messages: the log with filters, and one chain with everything in it.

import { api, errorText, withQuery } from '../api.js';
import { add, h, button, icon, replace, clockTime, fullTime, debounce, parseTime } from '../dom.js';
import { field, nextId } from '../forms.js';
import { act, confirmDialog } from '../modal.js';
import { programList, scope } from '../store.js';
import {
  MESSAGE_STATE_NAMES, chainCanStop, chainState, chainSteps, duration, flatTree, kindLabel, listWords, messageState, plural, reasonText, runOutcome,
  starterText, stateTone, teamsHash, unitPath, unitTree,
} from '../teams-model.js';
import { emptyNote, kindBadge, patchList, quotedText, section, setText } from './teams-parts.js';

const PAGE = 50;
const LONG_TEXT = 240; // characters; longer texts and those with many lines are shown in part
const EMPTY = { unit: '', program: '', kind: '', state: '' };
let filters = { ...EMPTY }; // kept while the page is open, also after a look at a chain

const option = (value, text) => h('option', { value: String(value), text });
const millis = (iso) => parseTime(iso)?.getTime();

/** One message: {node, patch(message)}. inChain: its number can be jumped to, and there is no link to the chain. */
function messageRow(first, { inChain = false } = {}) {
  const sender = first.from ? first.from.name : 'Cybertron';
  const state = h('span', { class: 'log-state' }, h('span', { class: 'dot' }), h('span'));
  const text = h('p', { class: 'log-text', id: nextId('log-text'), text: first.text });
  const long = first.text.length > LONG_TEXT || first.text.split('\n').length > 3;
  const more = long ? h('button', { type: 'button', class: 'linkish', 'aria-expanded': 'false', 'aria-controls': text.id, text: 'Show all' }) : null;
  if (more) {
    text.classList.add('is-short');
    more.addEventListener('click', () => {
      const short = text.classList.toggle('is-short');
      more.textContent = short ? 'Show all' : 'Show less';
      more.setAttribute('aria-expanded', String(!short));
    });
  }
  const model = (end) => (end && end.model ? h('span', { class: 'muted small', text: end.model }) : null);
  const carries = listWords((first.may_carry_text_of || []).map((p) => p.name));
  const answers = first.reply_to == null ? null
    : inChain ? h('a', { class: 'small', href: teamsHash({ page: 'messages', chainId: first.chain_id }), text: `Answers ${first.reply_to}`, onClick: (e) => {
      e.preventDefault();
      const target = document.getElementById(`team-message-${first.reply_to}`);
      target?.scrollIntoView({ block: 'center' });
      target?.focus();
    } }) : h('span', { class: 'muted small', text: `Answers ${first.reply_to}` });
  const node = h('li', { class: 'log-entry', id: inChain ? `team-message-${first.id}` : null, tabIndex: -1 },
    h('div', { class: 'log-head' }, kindBadge(first.kind), h('span', { class: 'muted small', text: String(first.id) }),
      h('span', { class: 'log-who', text: `${sender} to ${first.to.name}` }), h('span', { class: 'spacer' }),
      h('time', { class: 'muted small', text: clockTime(first.created_at), title: fullTime(first.created_at) })),
    h('div', { class: 'team-quote' },
      h('p', { class: 'team-quote-from' }, h('span', null, first.from ? `Written by ${sender} ` : 'Written by Cybertron', model(first.from))),
      first.subject ? h('p', { class: 'team-quote-subject', text: first.subject }) : null, first.text ? text : null, more),
    carries ? h('p', { class: 'hint', text: `May also carry text from ${carries}.` }) : null,
    h('div', { class: 'log-foot' }, state, answers, h('span', { class: 'spacer' }),
      inChain || first.chain_id == null ? null : h('a', { class: 'small', href: teamsHash({ page: 'messages', chainId: first.chain_id }), 'aria-label': `Open chain ${first.chain_id} of message ${first.id}`, text: 'Open chain' })));
  return {
    node,
    patch(message) {
      const reason = reasonText(message.reason);
      state.className = `log-state is-${stateTone(message.state)}`;
      setText(state.lastChild, `${messageState(message.state, message.kind)}${reason ? `: ${reason}` : ''}`);
      state.title = message.ended_at || message.opened_at ? fullTime(message.ended_at || message.opened_at) : '';
    },
  };
}

// --- the log ------------------------------------------------------------------------------

function mountLog(container, ctx) {
  const subs = scope();
  const entries = new Map();
  let messages = []; // newest first
  let hasMore = false;
  let asked = 0;
  let dead = false;
  let pending = false; // something newer than the list is there

  const unit = h('select');
  const program = h('input', { type: 'search', list: 'team-program-names', value: filters.program, placeholder: 'Any program', autocomplete: 'off' });
  const names = h('datalist', { id: 'team-program-names' });
  const kind = h('select', null, option('', 'Any kind'), ['note', 'question', 'task', 'reply', 'outcome'].map((k) => option(k, kindLabel(k))));
  const state = h('select', null, option('', 'Any state'), MESSAGE_STATE_NAMES.map((s) => option(s, s === 'opened' ? 'Read or in progress' : messageState(s))));
  kind.value = filters.kind;
  state.value = filters.state;
  const clearBtn = button('Clear filters', { icon: 'close', cls: 'ghost' });
  const newBtn = button('New messages', { icon: 'download', cls: 'log-new' });
  newBtn.hidden = true;
  const note = h('div', { role: 'status' });
  const list = h('ul', { class: 'team-list', 'aria-label': 'Messages, newest first' });
  const olderBtn = button('Load older messages', { cls: 'ghost' });
  olderBtn.hidden = true;
  const root = h('div', { class: 'team-page' }, section('Messages', {
    hint: 'Everything programs have written to each other, as plain text.',
    action: button('Open the audit log', { icon: 'list', cls: 'ghost small', onClick: () => ctx.openSettings('audit', { action: 'team' }) }),
  }, h('div', { class: 'log-filters' }, field('Unit', unit), field('Program', program), field('Kind', kind), field('State', state), clearBtn), names, newBtn, note, list, olderBtn));
  add(container, root);

  const query = (extra) => withQuery('/api/teams/messages', {
    limit: PAGE, unit: filters.unit || null, program: filters.program || null, kind: filters.kind || null, state: filters.state || null, ...extra,
  });
  const filtered = () => Object.values(filters).some(Boolean);

  function render() {
    patchList(list, entries, messages, (m) => m.id, (m) => messageRow(m));
    olderBtn.hidden = !hasMore;
    replace(note, messages.length ? null : emptyNote(filtered() ? 'No message fits these filters.'
      : 'No messages yet. When programs write to each other, you can read it here.'));
  }

  async function load() {
    asked += 1;
    const mine = asked;
    pending = false;
    newBtn.hidden = true;
    clearBtn.hidden = !filtered();
    try {
      const res = await api.get(query());
      if (dead || mine !== asked) return;
      messages = res.messages;
      hasMore = res.has_more;
      render();
    } catch (err) {
      if (dead || mine !== asked) return;
      replace(note, h('p', { class: 'error-text', text: errorText(err) }), button('Retry', { icon: 'restart', onClick: load }));
    }
  }

  async function loadOlder() {
    const mine = asked;
    const last = messages[messages.length - 1];
    const res = await api.get(query({ before: last.id }));
    if (dead || mine !== asked) return;
    const known = new Set(messages.map((m) => m.id));
    const fresh = res.messages.filter((m) => !known.has(m.id));
    messages = [...messages, ...fresh];
    hasMore = res.has_more;
    render();
    if (fresh.length) entries.get(fresh[0].id).node.focus({ preventScroll: true });
  }

  /** What is on screen gets its new state; what is newer waits behind the button. */
  const refresh = debounce(async () => {
    if (dead) return;
    const mine = asked;
    try {
      const res = await api.get(query());
      if (dead || mine !== asked) return;
      const fresh = new Map(res.messages.map((m) => [m.id, m]));
      const newest = messages.length ? messages[0].id : 0;
      messages = messages.map((m) => fresh.get(m.id) || m);
      pending = res.messages.some((m) => m.id > newest);
      if (pending && !messages.length) {
        load();
        return;
      }
      newBtn.hidden = !pending;
      render();
    } catch (err) {
      console.warn('messages refresh failed', err);
    }
  }, 250);

  let unitsShown = null;
  function fillLists() {
    const { units } = ctx.data;
    const key = JSON.stringify([units.map((u) => [u.id, u.name, u.parent_id, u.position]), programList().map((p) => p.name)]);
    if (key === unitsShown) return;
    unitsShown = key;
    replace(unit, option('', 'Any unit'), flatTree(unitTree(units)).map((n) => option(n.unit.id, unitPath(units, n.unit.id))));
    unit.value = filters.unit;
    if (unit.selectedIndex < 0) {
      filters.unit = '';
      unit.value = '';
    }
    replace(names, programList().map((p) => h('option', { value: p.name })));
  }

  const changed = () => {
    filters = { unit: unit.value, program: program.value.trim(), kind: kind.value, state: state.value };
    load();
  };
  for (const select of [unit, kind, state]) select.addEventListener('change', changed);
  program.addEventListener('input', debounce(() => {
    if (!dead && program.value.trim() !== filters.program) changed();
  }, 300));
  clearBtn.addEventListener('click', () => {
    for (const input of [unit, program, kind, state]) input.value = '';
    changed();
    unit.focus();
  });
  newBtn.addEventListener('click', async () => {
    await load();
    if (!dead && messages.length) entries.get(messages[0].id)?.node.focus();
  });
  olderBtn.addEventListener('click', () => act(olderBtn, loadOlder, { failure: 'Not loaded' }));
  for (const topic of ['team.message', 'team.chain', 'resync']) subs.on(topic, refresh);

  fillLists();
  load();
  return {
    update: fillLists,
    destroy() {
      dead = true;
      subs.dispose();
      root.remove();
    },
  };
}

// --- one chain ----------------------------------------------------------------------------

function runRow(first) {
  const who = first.program_name || 'A deleted program';
  const line = h('p');
  const facts = h('p', { class: 'hint' });
  const started = first.kind === 'own' ? 'its own run' : `started by ${starterText(first.started_by)}`;
  return {
    node: h('li', { class: 'log-entry chain-run' }, h('div', { class: 'log-head' }, h('span', { class: 'badge', text: 'Run' }), h('span', { class: 'log-who', text: who }),
      h('span', { class: 'muted small', text: started }), h('span', { class: 'spacer' }),
      h('time', { class: 'muted small', text: clockTime(first.started_at || first.created_at), title: fullTime(first.started_at || first.created_at) })), line, facts),
    patch(run) {
      setText(line, runOutcome(run));
      const took = duration(millis(run.started_at), millis(run.ended_at));
      setText(facts, [
        run.level === 'full' ? 'With all its tools' : 'Could only look things up', plural(run.model_calls || 0, 'model call'), took ? `took ${took}` : '',
        run.opened_message_ids.length ? `read ${run.opened_message_ids.length === 1 ? 'message' : 'messages'} ${listWords(run.opened_message_ids.map(String))}` : '',
      ].filter(Boolean).join(' · '));
    },
  };
}

function itemRow(first) {
  const state = h('p', { class: 'hint' });
  const answer = h('div');
  return {
    node: h('li', { class: 'log-entry' }, h('div', { class: 'log-head' }, h('span', { class: 'badge badge-pin', text: 'For you' }),
      h('span', { class: 'log-who', text: `${first.program_name} asked you` }), h('span', { class: 'spacer' }),
      h('time', { class: 'muted small', text: clockTime(first.created_at), title: fullTime(first.created_at) })),
    quotedText(`Written by ${first.program_name}`, first.text, { subject: first.subject }), answer, state),
    patch(item) {
      if (item.answer && !answer.firstChild) add(answer, quotedText('Your answer', item.answer, { at: item.answered_at }));
      const reason = reasonText(item.reason);
      setText(state, { open: 'Waits for your answer under "Needs you".', answered: 'Your answer waits for the program.', delivered: 'The program has your answer.' }[item.state]
        || `Closed${reason ? `: ${reason}` : ''}`);
    },
  };
}

function mountChain(container, ctx, chainId) {
  const subs = scope();
  const entries = new Map();
  let chain = null;
  let dead = false;
  let asked = 0;

  const title = h('h2', { text: `Chain ${chainId}`, tabIndex: -1 });
  const stopBtn = button('Stop chain', { icon: 'stop', cls: 'danger small' });
  stopBtn.hidden = true;
  const summary = h('p', { role: 'status' });
  const list = h('ol', { class: 'chain-steps', 'aria-label': 'Messages and runs in order' });
  const note = h('div');
  const root = h('div', { class: 'team-page' }, h('section', { class: 'team-part', 'aria-label': `Chain ${chainId}` },
    h('div', null, h('a', { href: teamsHash({ page: 'messages' }), text: 'Back to all messages' })),
    h('div', { class: 'form-head' }, title, stopBtn), summary, note, list));
  add(container, root);

  function render() {
    const reason = reasonText(chain.reason);
    setText(summary, `${chainState(chain.state)}${reason ? `: ${reason}` : ''}. Started by ${starterText(chain.started_by)} in ${chain.program_name || 'a deleted program'}. `
      + `${plural(chain.messages.length, 'message')}, ${plural(chain.runs.length, 'run')}.`);
    const hadFocus = document.activeElement === stopBtn;
    stopBtn.hidden = !chainCanStop(chain);
    if (hadFocus && stopBtn.hidden) title.focus();
    patchList(list, entries, chainSteps(chain), (s) => s.key, (s) => {
      const row = s.type === 'message' ? messageRow(s.item, { inChain: true }) : s.type === 'run' ? runRow(s.item) : itemRow(s.item);
      return { node: row.node, patch: (step) => row.patch(step.item) };
    });
  }

  async function load() {
    asked += 1;
    const mine = asked;
    try {
      const res = await api.get(`/api/teams/chains/${chainId}`);
      if (dead || mine !== asked) return;
      chain = res;
      replace(note);
      render();
    } catch (err) {
      if (dead || mine !== asked || (chain && err.status !== 404)) return;
      replace(note, err.status === 404 ? emptyNote('This chain is no longer there. Old messages are removed after a while.')
        : h('p', { class: 'error-text', text: errorText(err) }));
    }
  }
  const soon = debounce(() => {
    if (!dead) load();
  }, 150);

  stopBtn.addEventListener('click', async () => {
    const yes = await confirmDialog({
      title: 'Stop chain', message: `Stop everything in chain ${chainId}?`,
      detail: 'Messages that wait are not delivered, open requests end, and runs that work on them stop. What is done already stays.', confirmLabel: 'Stop chain', danger: true,
    });
    if (!yes) return;
    await act(stopBtn, async () => {
      const res = await api.post(`/api/teams/chains/${chainId}/stop`);
      if (dead) return;
      asked += 1;
      chain = res;
      render();
    }, { success: 'The chain is stopped.', failure: 'Not stopped' });
  });
  for (const topic of ['team.chain', 'team.message']) {
    subs.on(topic, (event) => {
      if ((topic === 'team.chain' ? event.id : event.chain_id) === chainId) soon();
    });
  }
  subs.on('resync', soon);
  load();
  title.focus({ preventScroll: true });
  return {
    update() {},
    destroy() {
      dead = true;
      subs.dispose();
      root.remove();
    },
  };
}

export function mountTeamMessages(container, ctx, route) {
  let chainId = route.chainId;
  const mount = () => (chainId == null ? mountLog(container, ctx) : mountChain(container, ctx, chainId));
  let view = mount();
  return {
    update: () => view.update(),
    setRoute(next) {
      if (next.chainId === chainId) return;
      view.destroy();
      chainId = next.chainId;
      container.scrollTop = 0;
      view = mount();
    },
    destroy: () => view.destroy(),
  };
}
