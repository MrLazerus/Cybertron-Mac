// Settings > Role suggestions (SPEC section 13.10): changes that a program proposes to its own instructions.

import { api } from '../api.js';
import { h, ago, button, debounce, icon, replace } from '../dom.js';
import { act, confirmDialog } from '../modal.js';
import { getProgram, scope } from '../store.js';
import { empty, keepPlace, loaded, page, toggle } from './common.js';

const MARK = { in: ['+', 'Added: '], out: ['-', 'Removed: '], same: [' ', ''], gap: ['', ''] };
const DECIDED = { accepted: ['Accepted', 'badge-user'], rejected: ['Rejected', 'badge-off'], undone: ['Taken back', 'badge-pin'] };

/** Lines with a sign and a word for screen readers, never by color alone. */
function difference(lines) {
  return h('div', { class: 'sugg-diff', role: 'group', 'aria-label': 'The change' }, lines.map((line) => {
    if (line.kind === 'gap') return h('div', { class: 'sugg-gap', 'aria-hidden': 'true', text: '⋯' });
    const [sign, word] = MARK[line.kind];
    return h('div', { class: ['sugg-line', `is-${line.kind}`] }, h('span', { class: 'sugg-sign', 'aria-hidden': 'true', text: sign }), word ? h('span', { class: 'sr-only', text: word }) : null, h('span', { text: line.text || ' ' }));
  }));
}

export function mountSuggestions(container) {
  const live = scope();
  let alive = true;
  const open = h('ul', { class: 'sugg-list' });
  const none = empty('Nothing to decide. Suggestions appear here after a review.');
  const programs = h('ul', { class: 'dev-list' });
  const decided = h('ul', { class: 'sugg-list' });
  const noneDecided = empty('Nothing decided yet.');
  const slot = h('div', { class: 'stack' });
  const recorder = h('div');
  const nameOf = (id) => getProgram(id)?.name || 'A program';

  function openRow(s) {
    const decide = (btn, what, body) => act(btn, async () => {
      try {
        await api.post(`/api/admin/suggestions/${s.id}/${what}`, body);
      } finally {
        await read();
      }
    });
    const accept = button('Accept', { icon: 'check', cls: 'primary', disabled: !s.fits, title: `Accept this change for ${nameOf(s.program_id)}`, onClick: () => decide(accept, 'accept', { hash: s.hash }) });
    const reject = button('Reject', { title: `Reject this change for ${nameOf(s.program_id)}`, onClick: () => decide(reject, 'reject', {}) });
    return h('li', { class: 'sugg-item', 'data-key': s.id }, h('p', { class: 'dev-name', text: nameOf(s.program_id) }), h('p', { text: s.reason }),
      s.warnings.length ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: `Read this one with care. ${s.warnings.join(' ')}` })) : null,
      s.fits ? difference(s.diff) : h('p', { class: 'hint', text: 'The instructions have changed, and this no longer fits. Reject it.' }),
      h('div', { class: 'form-actions' }, h('span', { class: 'hint', text: `Suggested ${ago(s.at)} by ${s.model}` }), reject, accept));
  }
  function decidedRow(s) {
    const [text, cls] = DECIDED[s.status];
    const undo = s.status === 'accepted' ? button('Undo', { icon: 'reset', cls: 'small', title: `Take back this change for ${nameOf(s.program_id)}`, onClick: async () => {
      if (!(await confirmDialog({ title: 'Take back this change?', message: `The instructions of ${nameOf(s.program_id)} become what they were before it.`, confirmLabel: 'Take back' }))) return;
      await act(undo, () => api.post(`/api/admin/suggestions/${s.id}/undo`, {}));
      await read();
    } }) : null;
    return h('li', { class: 'sugg-item', 'data-key': s.id }, h('div', { class: 'section-head' }, h('p', null, h('span', { class: ['badge', cls], text }), h('span', { text: ` ${nameOf(s.program_id)}, ${ago(s.decided_at)}` })), undo), h('p', { class: 'hint', text: s.reason }),
      h('details', { class: 'advanced' }, h('summary', { text: 'The change' }), difference(s.diff)));
  }
  function programRow(p) {
    const busy = p.last?.status === 'running';
    const go = button(busy ? 'Reviewing' : 'Review now', { cls: 'small', disabled: busy, title: `Review ${p.name} now`, onClick: () => act(go, async () => {
      await api.post('/api/admin/suggestions/review', { program_id: p.id });
      await read();
    }) });
    const last = !p.last ? 'Not reviewed yet.' : busy ? 'The review is going on.' : `Last review ${ago(p.last.at)}: ${p.last.summary}`;
    return h('li', { class: 'dev-item', 'data-key': p.id }, h('div', { class: 'dev-words' }, h('p', { class: 'dev-name', text: p.name }), h('p', { class: 'hint', text: last }),
      p.problems ? h('p', { class: 'hint', text: `${p.problems} ${p.problems === 1 ? 'run' : 'runs'} with a problem since then.` }) : null), go);
  }
  let turn = 0;
  async function read() {
    const mine = ++turn;
    const data = await api.get('/api/admin/suggestions');
    if (!alive || mine !== turn) return data;
    keepPlace(open, () => replace(open, data.open.map(openRow)));
    none.hidden = data.open.length > 0;
    keepPlace(programs, () => replace(programs, data.programs.map(programRow)));
    keepPlace(decided, () => replace(decided, data.decided.map(decidedRow)));
    noneDecided.hidden = data.decided.length > 0;
    replace(recorder, data.recorder_on ? null : h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: 'The flight recorder is off. A review needs its records, so it will find nothing.' })));
    return data;
  }
  const auto = h('div');
  replace(container, page('Role suggestions', 'A program looks back at what went wrong, and suggests changes to its own instructions. Nothing changes until you accept it.', recorder, slot));
  loaded(slot, read, (data) => {
    replace(auto, toggle({
      title: 'Review by themselves after problems',
      hint: 'After runs in which something went wrong, at most every 6 hours for each program.',
      info: ['While this is on, a program whose runs had problems looks back at them when it is free, and its model suggests changes to its instructions.',
        'It changes no instructions by itself. Each suggestion waits here for you. A review is one more question to the AI model of the program.', 'To undo it, switch it off. Changes that you have accepted can be taken back one by one below.'],
      value: data.auto,
      confirm: { title: 'Review by themselves after problems?', message: 'Each review sends the instructions and a summary of the last runs to the AI model of the program. You still decide about every change.' },
      save: (on) => api.put('/api/admin/suggestions/settings', { auto: on }),
    }).node);
    return [
      h('section', { class: 'card stack' }, h('h2', { text: 'Waiting for you' }), open, none),
      h('section', { class: 'card stack' }, h('h2', { text: 'Reviews' }), auto, programs),
      h('section', { class: 'card stack' }, h('h2', { text: 'Decided' }), decided, noneDecided),
    ];
  }, () => alive);
  live.on('admin.suggestions', debounce(() => alive && read().catch(() => {}), 300));
  live.on('brain.updated', debounce(() => alive && read().catch(() => {}), 600));
  return {
    destroy() {
      alive = false;
      live.dispose();
      replace(container);
    },
  };
}
