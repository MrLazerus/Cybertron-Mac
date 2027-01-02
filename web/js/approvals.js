// Pending approvals: resolve calls and the global indicator in the topbar (SPEC §5).

import { api } from './api.js';
import { add, h, button, icon, replace, relTime } from './dom.js';
import { avatar } from './avatars.js';
import { state, on, emit, getProgram, pendingApprovals } from './store.js';
import { toast, toastError } from './modal.js';
import { alwaysOffered, originLine } from './teams-model.js';
import { approvalView, isGpuTool } from './gpu-texts.js';
import { REQUEST_TOOL } from './secrets-model.js';
import { APPROVAL_CARD, cardRows, toolIcon, toolLabel, toolSummary, prettyArgs } from './tools.js';
import { askerText } from './code-model.js';

/** decision: 'approve' | 'deny'. always adds the tool to the program's allow-list. */
export async function resolveApproval(id, decision, always = false) {
  try {
    await api.post(`/api/approvals/${id}`, { decision, always: Boolean(always) });
    return true;
  } catch (err) {
    // never_always: only "always allow" was refused. The approval still waits, so it must not go away here.
    if (err.status === 404 || (err.status === 409 && err.data?.code !== 'never_always')) {
      // Already resolved elsewhere (another tab, expiry): drop it locally.
      if (state.approvals.delete(Number(id))) {
        emit('approvals');
        toast('That approval was already resolved.', { kind: 'info' });
      }
      return false;
    }
    toastError(err, 'Approval failed');
    return false;
  }
}

/** The line that says whose messages are behind a call or a question; null when there is nothing to say. */
export function originNote(origin) {
  const text = originLine(origin);
  return text ? h('p', { class: 'origin-line', text }) : null;
}

/** What an approval card of a team's lead says, as labelled rows; null for every other tool. */
export function cardDetails(toolName, args) {
  if (toolName !== APPROVAL_CARD) return null;
  return h('dl', { class: 'card-rows' }, cardRows(args).map((row) => h('div', { class: ['card-row', row.long ? 'is-long' : ''] },
    h('dt', { text: row.label }), h('dd', { text: row.text }))));
}

/**
 * APPROVE / DENY / ALWAYS ALLOW buttons for one approval id. origin: of the approval or its message.
 * The fourth argument is either { always } (may "Always allow" be kept? the Code tab says no for some cards)
 * or the rule that wants the question, if one does. canAlways: false for a call that asks each time, because it
 * can send something out of Cybertron. A GPU job is asked about every single time, too.
 */
export function approvalActions(approvalId, toolName, origin = null, extra = null, canAlways = true) {
  const options = extra && typeof extra === 'object' && 'always' in extra ? extra : null;
  const rule = options ? null : extra;
  const mayKeep = options ? options.always !== false : true;
  const row = h('div', { class: 'approval-actions' });
  const decide = async (decision, always) => {
    for (const b of row.querySelectorAll('button')) b.disabled = true;
    const ok = await resolveApproval(approvalId, decision, always);
    if (!ok) for (const b of row.querySelectorAll('button')) b.disabled = false;
  };
  add(row,
    button('Approve', { icon: 'check', cls: 'approve', onClick: () => decide('approve', false) }),
    button('Deny', { icon: 'close', cls: 'danger', onClick: () => decide('deny', false) }),
    // When a rule wants the question, the server refuses "always": only the rule itself can be changed.
    mayKeep && !rule && canAlways !== false && alwaysOffered(origin) && !isGpuTool(toolName) ? button(ALWAYS_LABEL[toolName] || 'Always allow', {
      icon: 'shield',
      cls: 'ghost',
      title: ALWAYS_TITLE[toolName] || (toolName === REQUEST_TOOL ? 'Approve and stop asking for requests with the secrets of this resource on this program'
        : `Approve and stop asking for ${toolName || 'this tool'} on this program`),
      onClick: () => decide('approve', true),
    }) : null,
  );
  return row;
}

/** What a GPU job would do, in plain words; the rest is one tap away. gpu: the facts from the server. */
export function gpuApproval(gpu, args, programName, open = false) {
  const view = approvalView(gpu, args, programName);
  const details = h('details', { class: 'approval-detail' }, h('summary', { text: 'All details' }), h('pre', { text: prettyArgs(view.details) }));
  details.open = open;
  return h('div', { class: 'gpu-approval' },
    h('p', { class: 'gpu-approval-title' }, icon('chip'), h('span', { text: view.title })),
    view.facts.length ? h('dl', { class: 'facts' }, view.facts.map(([label, value]) => h('div', null, h('dt', { text: label }), h('dd', { text: value })))) : null,
    view.warnings.length ? h('ul', { class: 'gpu-warnings' }, view.warnings.map((text) => h('li', null, icon('warn'), h('span', { text })))) : null,
    details);
}

// What "Always allow" keeps for the coding agent: a rule of the Code tab (code_agent.py, _add_rule).
const ALWAYS_TITLE = {
  code_run_command: 'Approve, and stop asking about exactly this command in this program’s Code tab',
  code_edit_file: 'Approve, and stop asking about changes to files in this program’s Code tab',
  code_write_file: 'Approve, and stop asking about changes to files in this program’s Code tab',
};

// It is about all files, not only the one on the card: that has to be on the button itself.
const ALWAYS_LABEL = { code_edit_file: 'Always allow all file changes', code_write_file: 'Always allow all file changes' };

// The last three only need a card when one of the admin rules wants to be asked.
const CODE_WANTS = {
  code_edit_file: 'change this file',
  code_write_file: 'change this file',
  code_model_call: 'go on with this coding session, with this model',
  code_todo: 'write down these steps',
  code_explore: 'send a helper to look around',
};

/** A card of the coding agent in words: which program and model ask, for what, and why the user is asked. whole: with all the text of a file. said: with what the agent says about it. */
export function approvalAbout(approval, program, { whole = false, said = true } = {}) {
  const code = approval.code || {};
  const args = approval.args || {};
  const command = approval.tool === 'code_run_command';
  const what = command ? 'run this command' : CODE_WANTS[approval.tool] || 'read this';
  const asker = askerText(code);
  return h('div', { class: 'approval-about' },
    h('p', { class: 'approval-text' }, icon(code.outside ? 'globe' : 'shield'),
      h('span', { text: `${program?.name || 'The program'} wants to ${what}${code.outside ? ', outside the sandbox' : ''}. Allow it?` })),
    asker ? h('p', { class: 'hint', text: `Asked by the Code tab: ${asker}` }) : null,
    h('pre', { class: 'tool-pre', tabIndex: 0, text: command ? args.command || '' : args.path || args.task || toolSummary(approval.tool, args) }),
    whole && !command ? fileText(approval.tool, args) : null,
    code.cut ? warning('Only a part of this is shown', 'It is too long for a card, so the middle is left out. Deny it if you want to see all of it first, and ask the agent for smaller steps.') : null,
    code.unseen ? warning('Characters that cannot be seen, or that change the order of the text', `${code.unseen}. They are written out here as ⟨U+…⟩. Somebody may want to hide something.`) : null,
    code.reason ? h('p', { text: code.reason }) : null,
    said && command && args.reason ? h('p', { class: 'hint', text: `The agent says: ${args.reason}` }) : null,
    code.private ? h('p', { text: 'If you approve, this command can read the program’s own keys and logins.' }) : null,
    code.wide ? h('p', { text: 'If you approve, this command can change files anywhere in the program’s home folder, not only in the project.' }) : null,
    code.later?.length ? warning('These files changed since you were last asked. Other tools run or read them later:', null,
      h('ul', { class: 'code-later' }, code.later.map((path) => h('li', null, h('code', { text: path })))),
      h('p', { text: 'This command does not run what is in them, but something else could later, with network access. Have a look at them in the Code tab if you did not expect this.' })) : null,
    code.lost ? warning('Cybertron lost track of an earlier command', 'The program’s tools stopped while a command was running, and started again. So changes that it made to files which other tools run later may not be listed here. Deny this if you did not expect that, and look at the files first.') : null,
    code.addresses?.length ? warning('git sends things to, and gets them from, these addresses if this command uses it:', null,
      h('ul', { class: 'code-later' }, code.addresses.map((line) => h('li', null, h('code', { text: line })))),
      h('p', { text: 'They are in settings of git that may have changed. Check that you know them.' })) : null,
    code.outside ? h('p', { class: 'hint', text: 'If you approve, this one command runs with network access. You are asked again the next time.' }) : null);
}

const warning = (title, text, ...more) => h('div', { class: 'callout callout-warn' }, icon('warn'), h('div', null, h('strong', { text: title }), text ? h('p', { text }) : null, more));

/** What a change to a file is about, from beginning to end. */
export function fileText(tool, args) {
  const part = (label, text, none) => {
    const lines = (text || '').split('\n').length;
    return [h('div', { class: 'label', text: label }), lines > 12 || (text || '').length > 1200
      ? h('p', { class: 'hint', text: `${lines.toLocaleString('en-US')} ${lines === 1 ? 'line' : 'lines'}, ${text.length.toLocaleString('en-US')} characters. Scroll in the box to read all of it.` }) : null,
    h('pre', { class: 'tool-pre', tabIndex: 0, text: text || none })];
  };
  if (tool === 'code_write_file') return part('The file would be', args.content, '(empty)');
  if (tool !== 'code_edit_file') return null;
  return [part(args.replace_all ? 'Replace every occurrence of' : 'Replace', args.old, ''), part('with', args.new, '(nothing)')];
}

/**
 * Topbar indicator: hidden when nothing is pending, otherwise a pulsing count that opens a
 * popover listing every pending approval across all programs.
 */
export function initApprovalsIndicator(btn, { openProgram }) {
  const countEl = h('span', { class: 'count', text: '0' });
  replace(btn, icon('shield'), h('span', { class: 'btn-label', text: 'Approvals' }), countEl);
  const pop = h('div', { class: 'popover approvals-pop panel', role: 'dialog', 'aria-label': 'Pending approvals', hidden: true });
  add(document.body, pop);
  let open = false;

  function place() {
    const rect = btn.getBoundingClientRect();
    pop.style.top = `${Math.round(rect.bottom + 8)}px`;
    pop.style.right = `${Math.max(8, Math.round(window.innerWidth - rect.right))}px`;
  }

  function renderList() {
    const items = pendingApprovals();
    if (!items.length) {
      replace(pop, h('p', { class: 'empty', text: 'No approvals pending.' }));
      return;
    }
    replace(pop,
      h('h2', { class: 'pop-title', text: `${items.length} pending approval${items.length === 1 ? '' : 's'}` }),
      h('ul', { class: 'approvals-list' }, items.map((approval) => {
        const program = getProgram(approval.program_id);
        return h('li', { class: 'approval-item' },
          h('div', { class: 'approval-head' },
            avatar(program || { name: '?' }, 'sm'),
            h('button', {
              type: 'button',
              class: 'linkish',
              text: program ? program.name : `Program ${approval.program_id}`,
              onClick: () => {
                setOpen(false);
                openProgram(approval.program_id, approval.code ? 'code' : 'chat');
              },
            }),
            h('span', { class: 'muted small', text: relTime(approval.created_at) })),
          // Without a card of a job (a rule asks about a tool that only looks) the name of the tool has to be there.
          approval.gpu && isGpuTool(approval.tool) ? gpuApproval(approval.gpu, approval.args, program?.name) : [
            approval.code ? approvalAbout(approval, program, { whole: true }) : h('div', { class: 'approval-tool' }, icon(toolIcon(approval.tool)),
              h('span', { class: 'label', text: toolLabel(approval.tool) }),
              h('span', { class: 'approval-args', text: toolSummary(approval.tool, approval.args) })),
            cardDetails(approval.tool, approval.args) || h('details', { class: 'approval-detail' }, h('summary', { text: 'Arguments' }),
              h('pre', { text: prettyArgs(approval.args) }))],
          originNote(approval.origin),
          approval.rule && approval.rule.text ? h('p', { class: 'approval-rule', text: approval.rule.text }) : null,
          approvalActions(approval.id, approval.tool, approval.origin,
            approval.code ? { always: Boolean(approval.code.always) } : approval.rule, approval.can_always));
      })));
  }

  function setOpen(value) {
    open = value;
    pop.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
    if (open) {
      renderList();
      place();
    }
  }

  function refresh() {
    const count = state.approvals.size;
    btn.hidden = count === 0;
    countEl.textContent = String(count);
    btn.setAttribute('aria-label', `${count} pending approval${count === 1 ? '' : 's'}`);
    if (count === 0) setOpen(false);
    else if (open) renderList();
  }

  btn.setAttribute('aria-haspopup', 'dialog');
  btn.addEventListener('click', () => setOpen(!open));
  document.addEventListener('mousedown', (e) => {
    if (open && !pop.contains(e.target) && !btn.contains(e.target)) setOpen(false);
  });
  document.addEventListener('keydown', (e) => {
    if (open && e.key === 'Escape') {
      setOpen(false);
      btn.focus();
    }
  });
  window.addEventListener('resize', () => {
    if (open) place();
  });
  on('approvals', refresh);
  on('programs', refresh);
  refresh();
}
