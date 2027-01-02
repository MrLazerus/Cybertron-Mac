// Teams > Needs you: everything that needs_you of the server counts, and how to settle it.

import { api, errorText } from '../api.js';
import { add, h, button, icon, busy } from '../dom.js';
import { field } from '../forms.js';
import { act, confirmDialog, toast, toastError } from '../modal.js';
import { LIMIT_LABELS, holdText, itemSources, needsParts, neighbour, plural, ruleSentence, teamsHash } from '../teams-model.js';
import { changeDialog, confirmationCard, confirmationKey, emptyNote, patchList, quotedText, section, setText, switchRow } from './teams-parts.js';

const ANSWER_CHARS = 8000; // team_tools.ANSWER_CHARS
// Half-written answers by item: {text, work}. They outlive the page, like the drafts of the chat.
const drafts = new Map();

export function mountTeamNeeds(container, ctx) {
  let dead = false;
  const heading = h('h2', { class: 'sr-only', text: 'What needs you', tabIndex: -1 });
  const fine = h('div', { class: 'needs-fine', role: 'status' }, icon('check', 'big'), h('p', { text: 'Nothing needs you right now.' }),
    h('p', { class: 'hint', text: 'Questions from your programs, held messages and closed links show up here.' }));

  const list = () => h('ul', { class: 'team-list' });
  const part = (title, hint, action = null) => {
    const ul = list();
    return { ul, entries: new Map(), node: section(title, { hint, action }, ul) };
  };
  const items = part('Your programs ask', 'Your answer starts a run of the program that asked.');
  const releaseAll = button('Release all', { icon: 'play', cls: 'small', onClick: () => release(releaseAll) });
  const held = part('Messages on hold', 'The program still works for you. Only messages from other programs wait.', releaseAll);
  const closed = part('Links that closed', 'These were open. Messages over them wait until you confirm.');
  const passes = part('Messages that wait for a pass', 'They were sent already, and are delivered once you give the pass.');
  const reached = part('Limits reached', 'New runs wait. They go on by themselves once enough time has passed.');
  const broken = part('Cannot be read', 'Nothing is sent or delivered until this is settled.');
  const unclear = part('Access not certain', 'A change of what these programs can get at has failed. Make the change again in the settings of the program; until then they take no part in messages.');
  const answered = part('Answered', 'These wait for the program and need nothing more from you.');
  const waiting = h('p', { class: 'hint' });
  add(container, h('div', { class: 'team-page' }, heading, fine, items.node, held.node, closed.node, passes.node, reached.node, broken.node, unclear.node, answered.node, waiting));

  async function release(btn, programId = null) {
    const ids = ctx.data.held.map((x) => x.program_id);
    const next = programId == null ? null : neighbour(ids, programId);
    const done = await act(btn, async () => {
      await api.post('/api/teams/release', programId == null ? {} : { program_id: programId });
      await ctx.reload();
      return true;
    }, { success: 'Messages are delivered again.', failure: 'Not released' });
    if (done && !dead) (held.entries.get(next)?.node.querySelector('button') || heading).focus();
  }

  /** An item on the list. Its box is made once and stays, whatever arrives meanwhile. */
  function itemCard(first) {
    const { id } = first;
    const draft = drafts.get(id) || { text: '', work: false };
    const text = h('textarea', { rows: 4, maxLength: ANSWER_CHARS, value: draft.text });
    const work = h('input', { type: 'checkbox', checked: draft.work });
    const keep = () => drafts.set(id, { text: text.value, work: work.checked });
    text.addEventListener('input', keep);
    work.addEventListener('change', keep);
    const problem = h('p', { class: 'field-error', role: 'alert' });
    const send = button('Send answer', { icon: 'send', cls: 'primary', type: 'submit' });
    const close = button('Close without an answer', { cls: 'ghost' });
    const sources = itemSources(first);
    // Only for an item from a run that may just look things up: every other one goes on with all its tools anyway.
    const form = h('form', { class: 'needs-answer' }, field('Your answer', text), first.read_only ? switchRow(work, {
      box: true, title: 'The program may act on this answer',
      hint: 'It asked while it was working on a question of another program, where it can only look things up.',
      info: 'Without this, the program reads your answer and can look things up, but it cannot change anything because of it. With this, it may use all its tools for this answer. It still asks for approval where its settings say so.',
    }) : h('p', { class: 'hint', text: 'The program goes on with its work after your answer, with all its tools.' }), problem, h('div', { class: 'team-card-actions' }, send, close));

    const leave = () => {
      const ids = needsParts(ctx.data).open.map((e) => e.id);
      return neighbour(ids, id);
    };
    const focusNext = (next) => {
      if (!dead) (items.entries.get(next)?.node.querySelector('textarea') || heading).focus();
    };
    const gone = (err) => {
      // It was answered elsewhere or has ended: what was typed stays in the box, to be copied.
      problem.textContent = `${errorText(err)} Your text was not sent. You can still copy it.`;
      text.readOnly = true;
      send.hidden = true;
      close.hidden = true;
      work.disabled = true;
      stuck.add(id);
    };
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (send.hidden || send.disabled) return;
      if (!text.value.trim()) {
        problem.textContent = 'Write an answer first.';
        text.focus();
        return;
      }
      problem.textContent = '';
      const next = leave();
      try {
        await busy(send, () => api.post(`/api/teams/escalations/${id}/answer`, { text: text.value, allow_work: work.checked }));
      } catch (err) {
        if (err.data?.code === 'escalation_closed') gone(err);
        else problem.textContent = errorText(err);
        return;
      }
      drafts.delete(id);
      toast('Your answer is on its way.', { kind: 'ok' });
      await ctx.reload().catch(() => {});
      focusNext(next);
    });
    text.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) {
        e.preventDefault();
        form.requestSubmit();
      }
    });
    close.addEventListener('click', async () => {
      const yes = await confirmDialog({
        title: 'Close without an answer', message: `Close this item of ${first.program_name}?`, detail: 'The program is told that you closed it.', confirmLabel: 'Close item',
      });
      if (!yes) return;
      const next = leave();
      try {
        await busy(close, () => api.post(`/api/teams/escalations/${id}/close`));
      } catch (err) {
        if (err.data?.code === 'escalation_closed') gone(err);
        else toastError(err, 'Not closed');
        return;
      }
      drafts.delete(id);
      await ctx.reload().catch(() => {});
      focusNext(next);
    });
    return {
      node: h('li', { class: 'card team-card' }, quotedText(`${first.program_name} writes`, first.text, { subject: first.subject, at: first.created_at }),
        sources ? h('p', { class: 'hint', text: sources }) : null, chainLink(first), form),
      patch() {},
    };
  }
  // Items that ended while there was a text in their box: they stay on screen until the page is left.
  const stuck = new Set();
  const last = new Map();

  const chainLink = (item) => h('div', null, h('a', { class: 'small', href: teamsHash({ page: 'messages', chainId: item.chain_id }), text: 'See what led to this' }));

  function answeredCard(first) {
    const wait = h('p', { class: 'hint' });
    return {
      node: h('li', { class: 'card team-card' }, quotedText(`${first.program_name} writes`, '', { subject: first.subject }), quotedText('Your answer', first.answer, { at: first.answered_at }), wait, chainLink(first)),
      patch: (item) => setText(wait, item.waits_for ? `Not delivered yet: ${item.waits_for}.` : 'Will be delivered in a moment.'),
    };
  }

  function heldCard(first) {
    const id = first.program_id;
    const name = h('h3');
    const why = h('p');
    const btn = button('Release messages', { icon: 'play', cls: 'small' });
    btn.addEventListener('click', () => release(btn, id));
    return {
      node: h('li', { class: 'card team-card' }, name, why, h('div', { class: 'team-card-actions' }, btn)),
      patch(item) {
        setText(name, ctx.programName(id));
        setText(why, holdText(item.reason));
        btn.setAttribute('aria-label', `Release messages for ${ctx.programName(id)}`);
      },
    };
  }

  const limitCard = (name) => {
    const words = LIMIT_LABELS[name] || { label: name, hint: '' };
    const now = h('p', { text: '' });
    return {
      node: h('li', { class: 'card team-card' }, h('h3', { text: words.label }), h('p', { class: 'hint', text: words.hint }), now,
        h('div', { class: 'team-card-actions' }, h('a', { href: teamsHash(), text: 'Change limits' }))),
      patch: () => setText(now, `The limit is ${ctx.data.limits[name]?.value ?? 'not known'}.`),
    };
  };

  /** A rule with a Delete button, or (key "problem") the words of the server. */
  function brokenCard(first) {
    const text = h('p');
    const remove = first.rule ? button('Delete rule', { icon: 'trash', cls: 'small danger', onClick: () => changeDialog(ctx, {
      title: 'Delete rule', confirmLabel: 'Delete rule', danger: true, note: 'What this rule said cannot be read any more.',
      changes: () => [{ op: 'rule.delete', id: first.rule.id }], onSaved: () => heading.focus(),
    }) }) : null;
    return {
      node: h('li', { class: 'card team-card' }, text, remove ? h('div', { class: 'team-card-actions' }, remove) : null),
      patch: (item) => setText(text, item.rule ? ruleSentence(item.rule, ctx.nameOf) : item.text),
    };
  }

  function unclearCard(first) {
    const name = h('h3');
    return {
      node: h('li', { class: 'card team-card' }, name, h('p', { text: first.what === 'environment' ? 'It is not certain which passwords and keys it has.' : 'It is not certain what it may reach.' }),
        h('div', { class: 'team-card-actions' }, h('a', { href: `#/program/${first.program_id}/${first.what === 'environment' ? 'resources' : 'settings'}`, text: 'Open its settings' }))),
      patch: () => setText(name, ctx.programName(first.program_id)),
    };
  }

  function draw(target, values, keyOf, make) {
    patchList(target.ul, target.entries, values, keyOf, make);
    target.node.hidden = !values.length;
  }

  function update() {
    const parts = needsParts(ctx.data);
    const openIds = new Set(parts.open.map((e) => e.id));
    for (const item of parts.open) last.set(item.id, item);
    // Somebody else ended an item in which the user was writing: keep the box and say so.
    for (const [id, item] of last) {
      if (openIds.has(id)) continue;
      const box = items.entries.get(id)?.node.querySelector('textarea');
      if (!stuck.has(id) && box && drafts.get(id)?.text.trim() && !box.readOnly) stuck.add(id);
      if (!stuck.has(id)) last.delete(id);
      else parts.open.push(item);
    }
    draw(items, parts.open, (e) => e.id, itemCard);
    for (const id of stuck) {
      const node = items.entries.get(id)?.node;
      const box = node?.querySelector('textarea');
      if (!box || box.readOnly) continue;
      box.readOnly = true;
      for (const btn of node.querySelectorAll('form .team-card-actions button')) btn.hidden = true;
      node.querySelector('.field-error').textContent = 'This item has ended meanwhile. Your text was not sent. You can still copy it.';
    }
    draw(held, parts.held, (x) => x.program_id, heldCard);
    releaseAll.hidden = parts.held.length < 2;
    draw(closed, parts.closed, confirmationKey, (item) => confirmationCard(ctx, item, () => heading));
    draw(passes, parts.passes, confirmationKey, (item) => confirmationCard(ctx, item, () => heading));
    draw(reached, parts.reached, (name) => name, limitCard);
    draw(broken, [...(ctx.data.problem ? [{ key: 'problem', text: ctx.data.problem }] : []), ...parts.badRules.map((rule) => ({ key: `rule-${rule.id}`, rule }))], (x) => x.key, brokenCard);
    draw(unclear, parts.unclear, (x) => x.program_id, unclearCard);
    draw(answered, parts.answered, (e) => e.id, answeredCard);
    fine.hidden = [parts.open, parts.held, parts.closed, parts.passes, parts.reached, parts.badRules, parts.unclear].some((x) => x.length) || Boolean(ctx.data.problem);
    waiting.hidden = !parts.waiting.length;
    const text = `Not urgent: ${plural(parts.waiting.length, 'link or pass', 'links or passes')} ${parts.waiting.length === 1 ? 'waits' : 'wait'} for your confirmation under `;
    if (!waiting.hidden && waiting.dataset.text !== text) {
      waiting.dataset.text = text;
      waiting.textContent = text;
      add(waiting, h('a', { href: teamsHash({ page: 'links' }), text: 'Who can talk' }), '.');
    }
  }

  update();
  return {
    update,
    setRoute() {},
    destroy() {
      dead = true;
      for (const id of stuck) drafts.delete(id);
    },
  };
}
