// Elements of the Code tab's conversation: messages, tool cards and diffs (SPEC "Deviations", Code tab).

import { add, clockTime, fullTime, h, icon } from './dom.js';
import { setMarkdown } from './markdown.js';
import { approvalActions, approvalAbout } from './approvals.js';
import { toolIcon, toolLabel, toolStatusLabel, toolSummary } from './tools.js';
import { diffRows, diffTotals, shownPath } from './code-model.js';

const SIGN = { add: '+', del: '−', same: ' ', gap: '' };

/** A diff with line numbers. The sign is text, so that it does not depend on colours. */
export function diffView(diff, { label = 'Changes' } = {}) {
  const rows = diffRows(diff);
  if (!rows.length) return h('p', { class: 'hint', text: 'No difference in the text.' });
  return h('div', { class: 'code-diff', role: 'group', 'aria-label': `${label}: ${diff.added} lines added, ${diff.removed} removed`, tabIndex: 0 },
    h('div', { class: 'code-diff-rows' }, rows.map((row) => h('div', { class: `cd-row cd-${row.kind}` },
      h('span', { class: 'cd-num', 'aria-hidden': 'true', text: row.old ?? '' }),
      h('span', { class: 'cd-num', 'aria-hidden': 'true', text: row.now ?? '' }),
      h('span', { class: 'cd-sign', text: SIGN[row.kind] }),
      h('span', { class: 'cd-text', text: row.text || ' ' })))),
    diff.cut ? h('p', { class: 'hint cd-cut', text: 'The rest is not shown: this change is very long.' }) : null);
}

function thinking(message) {
  const live = message.streaming && !message.content;
  return h('details', { class: ['thinking', live ? 'is-live' : ''], dataset: { part: 'thinking' } },
    h('summary', null, icon('brain'), h('span', { text: live ? 'Thinking…' : 'Thinking' })),
    h('div', { class: 'thinking-text', text: message.reasoning }));
}

function textMessage(message) {
  if (message.role === 'user') {
    return h('article', { class: 'msg msg-user' },
      h('span', { class: 'sr-only', text: 'You:' }),
      h('div', { class: 'bubble code-bubble', text: message.content }),
      h('div', { class: 'msg-meta' }, h('time', { text: clockTime(message.created_at), title: fullTime(message.created_at) })));
  }
  const body = h('div', { class: 'md' });
  if (message.content) setMarkdown(body, message.content);
  return h('article', { class: ['msg', 'msg-text', message.streaming && message.content ? 'is-streaming' : ''] },
    message.reasoning.trim() ? thinking(message) : null,
    message.content ? body : null);
}

function resultLabel(tool) {
  if (tool.status === 'error') return tool.exit_code ? `Failed with exit code ${tool.exit_code}` : 'What went wrong';
  return tool.name === 'run_command' ? 'Output' : 'Result';
}

const RAN = { running: 'It runs with network access.', ok: 'It ran with network access.', cancelled: 'It was stopped, and may have run in part, with network access.' };

/** ctx: {program, session, openFile(path, view), approval(id) → approval or null}. */
function toolMessage(message, ctx) {
  const tool = message.tool || {};
  const status = tool.status || 'running';
  const args = tool.args || {};
  const waiting = status === 'awaiting_approval';
  const files = tool.files || [];
  const body = h('div', { class: 'tool-body' });
  if (tool.name === 'run_command') {
    add(body, h('pre', { class: 'tool-pre code-command', text: args.command || '' }));
    if (args.reason) add(body, h('p', { class: 'hint', text: `The agent says: ${args.reason}` }));
    if (tool.outside && tool.approved) add(body, h('p', { class: 'hint', text: `You approved this one. ${RAN[status] || RAN.ok}` }));
  }
  if (tool.name === 'explore') add(body, h('p', { text: args.task || '' }));
  if (tool.diff) add(body, diffView(tool.diff, { label: args.path || 'Changes' }));
  else if (waiting && tool.name === 'write_file') add(body, h('div', { class: 'label', text: 'The file would be' }), h('pre', { class: 'tool-pre', text: args.content || '(empty)' }));
  else if (tool.name === 'edit_file' && (waiting || status !== 'ok')) {
    add(body, h('div', { class: 'label', text: args.replace_all ? 'Replace every occurrence of' : 'Replace' }), h('pre', { class: 'tool-pre', text: args.old || '' }),
      h('div', { class: 'label', text: 'with' }), h('pre', { class: 'tool-pre', text: args.new || '(nothing)' }));
  }
  if (tool.steps?.length) {
    add(body, h('div', { class: 'label', text: 'Where the helper looked' }),
      h('ol', { class: 'code-steps' }, tool.steps.map((step) => h('li', { text: step }))));
  }
  if (tool.result && !(tool.diff && status === 'ok')) {
    add(body, h('div', { class: 'label', text: resultLabel(tool) }),
      h('pre', { class: ['tool-pre', status === 'error' ? 'is-error' : ''], tabIndex: 0, text: tool.result }));
  } else if (status === 'running') {
    add(body, h('p', { class: 'hint', text: 'Running…' }));
  }
  if (files.length) {
    add(body, h('div', { class: 'code-files-line' }, h('span', { class: 'label', text: files.length === 1 ? 'File' : 'Files' }),
      files.slice(0, 12).map((path) => h('button', {
        type: 'button', class: 'linkish', text: shownPath(path, ctx.session.folder), onClick: () => ctx.openFile(path, 'diff'),
      })),
      files.length > 12 ? h('span', { class: 'muted small', text: `and ${files.length - 12} more, see Changes` }) : null));
  }
  const card = h('details', { class: ['tool-card', `ts-${status}`], dataset: { part: 'card' } },
    h('summary', null,
      h('span', { class: 'tool-icon' }, icon(toolIcon(`code_${tool.name}`))),
      h('span', { class: 'tool-name', text: toolLabel(`code_${tool.name}`) }),
      h('span', { class: 'tool-args', text: toolSummary(`code_${tool.name}`, args) }),
      tool.diff ? h('span', { class: 'code-totals', text: diffTotals(tool.diff) }) : null,
      h('span', { class: 'tool-status' }, h('span', { class: 'dot' }), toolStatusLabel(status))),
    body);
  // Edits are what the user wants to see; everything else opens on a click.
  card.open = waiting || Boolean(tool.diff);
  const el = h('article', { class: 'msg msg-tool' }, card);
  if (waiting && tool.approval_id != null) {
    add(el, h('div', { class: 'approval-card' },
      approvalAbout(ctx.approval(tool.approval_id) || { tool: `code_${tool.name}`, args, code: { reason: tool.reason, outside: tool.outside, always: tool.always, model: ctx.session.model } }, ctx.program),
      approvalActions(tool.approval_id, `code_${tool.name}`, { always: Boolean(tool.always) })));
  }
  return el;
}

/**
 * More text for a message that is on the screen, without a new element: so the place somebody reads at stays. While
 * they have some of the answer selected it waits, and catches up with the next piece. False when it needs a new one.
 */
export function growCodeMessage(el, message) {
  if (!el || message.kind !== 'text' || message.role === 'user') return false;
  const thought = el.querySelector('div.thinking-text');
  const body = el.querySelector('div.md');
  if (Boolean(thought) !== Boolean(message.reasoning.trim()) || Boolean(body) !== Boolean(message.content)) return false;
  if (thought) {
    const node = thought.firstChild;
    if (node && message.reasoning.startsWith(node.data)) {
      if (message.reasoning.length > node.data.length) node.appendData(message.reasoning.slice(node.data.length));
    } else {
      thought.textContent = message.reasoning;
    }
  }
  const selection = window.getSelection?.();
  if (body && !(selection && !selection.isCollapsed && body.contains(selection.anchorNode))) setMarkdown(body, message.content);
  return true;
}

/** The element of a message. ``prev``: the one it takes the place of; what the user opened stays open. */
export function renderCodeMessage(message, ctx, prev = null) {
  let el;
  if (message.kind === 'notice') {
    el = h('div', { class: 'msg msg-notice', role: 'note' }, h('span', { class: 'notice-line' }),
      h('span', { class: 'notice-text', text: message.content, title: fullTime(message.created_at) }), h('span', { class: 'notice-line' }));
  } else if (message.kind === 'error') {
    el = h('article', { class: 'msg msg-error' },
      h('header', { class: 'card-head' }, icon('warn'), h('span', { class: 'label', text: 'Stopped by a problem' }),
        h('time', { class: 'msg-time', text: clockTime(message.created_at) })),
      h('div', { class: 'error-body', text: message.content }));
  } else if (message.kind === 'tool') {
    el = toolMessage(message, ctx);
  } else {
    el = textMessage(message);
  }
  const status = message.tool?.status || '';
  el.dataset.status = status;
  if (prev) {
    for (const node of el.querySelectorAll('details[data-part]')) {
      const before = prev.querySelector(`details[data-part="${node.dataset.part}"]`);
      // A card that waited for the user was open for that reason: afterwards it follows the rule for its kind.
      if (before && prev.dataset.status !== 'awaiting_approval' && (before.open || !message.tool?.diff)) node.open = before.open || (status === 'awaiting_approval');
    }
  }
  return el;
}
