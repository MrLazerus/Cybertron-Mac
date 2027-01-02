// Pending approvals: resolve calls and the global indicator in the topbar (SPEC §5).

import { api } from './api.js';
import { add, h, button, icon, replace, relTime } from './dom.js';
import { avatar } from './avatars.js';
import { state, on, emit, getProgram, pendingApprovals } from './store.js';
import { toast, toastError } from './modal.js';
import { alwaysOffered, originLine } from './teams-model.js';
import { approvalView, isGpuTool } from './gpu-texts.js';
import { toolIcon, toolLabel, toolSummary, prettyArgs } from './tools.js';
import { askerText } from './code-model.js';

/** decision: 'approve' | 'deny'. always adds the tool to the program's allow-list. */
export async function resolveApproval(id, decision, always = false) {
  try {
    await api.post(`/api/approvals/${id}`, { decision, always: Boolean(always) });
    return true;
  } catch (err) {
    if (err.status === 404 || err.status === 409) {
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

/** APPROVE / DENY / ALWAYS ALLOW buttons for one approval id. origin: of the approval or its message. always: may it be kept? */
export function approvalActions(approvalId, toolName, origin = null, { always: mayKeep = true } = {}) {
  const row = h('div', { class: 'approval-actions' });
  const decide = async (decision, always) => {
    for (const b of row.querySelectorAll('button')) b.disabled = true;
    const ok = await resolveApproval(approvalId, decision, always);
    if (!ok) for (const b of row.querySelectorAll('button')) b.disabled = false;
  };
  add(row,
    button('Approve', { icon: 'check', cls: 'approve', onClick: () => decide('approve', false) }),
    button('Deny', { icon: 'close', cls: 'danger', onClick: () => decide('deny', false) }),
    mayKeep && alwaysOffered(origin) && !isGpuTool(toolName) ? button('Always allow', {
      icon: 'shield',
      cls: 'ghost',
      title: ALWAYS_TITLE[toolName] || `Approve and stop asking for ${toolName || 'this tool'} on this program`,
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

// What "Always allow" keeps for the coding agent: a rule of the Code tab (code_agent.py, _add_rule).
const ALWAYS_TITLE = {
  code_run_command: 'Approve, and stop asking about exactly this command in this program’s Code tab',
  code_edit_file: 'Approve, and stop asking about changes to files in this program’s Code tab',
  code_write_file: 'Approve, and stop asking about changes to files in this program’s Code tab',
};

/** A card of the coding agent in words: which program and model ask, for what, and why the user is asked. */
export function approvalAbout(approval, program) {
  const code = approval.code || {};
  const args = approval.args || {};
  const command = approval.tool === 'code_run_command';
  const what = command ? 'run this command' : approval.tool === 'code_edit_file' || approval.tool === 'code_write_file' ? 'change this file' : 'read this';
  const asker = askerText(code);
  return h('div', { class: 'approval-about' },
    h('p', { class: 'approval-text' }, icon(code.outside ? 'globe' : 'shield'),
      h('span', { text: `${program?.name || 'The program'} wants to ${what}${code.outside ? ', outside the sandbox' : ''}. Allow it?` })),
    asker ? h('p', { class: 'hint', text: `Asked by the Code tab: ${asker}` }) : null,
    h('pre', { class: 'tool-pre', text: command ? args.command || '' : args.path || toolSummary(approval.tool, args) }),
    code.reason ? h('p', { text: code.reason }) : null,
    command && args.reason ? h('p', { class: 'hint', text: `The agent says: ${args.reason}` }) : null,
    code.outside ? h('p', { class: 'hint', text: 'If you approve, this one command runs with network access. You are asked again the next time.' }) : null);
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
          isGpuTool(approval.tool) ? gpuApproval(approval.gpu, approval.args, program?.name) : [
            approval.code ? approvalAbout(approval, program) : h('div', { class: 'approval-tool' }, icon(toolIcon(approval.tool)),
              h('span', { class: 'label', text: toolLabel(approval.tool) }),
              h('span', { class: 'approval-args', text: toolSummary(approval.tool, approval.args) })),
            h('details', { class: 'approval-detail' }, h('summary', { text: 'Arguments' }),
              h('pre', { text: prettyArgs(approval.args) }))],
          originNote(approval.origin),
          approvalActions(approval.id, approval.tool, approval.origin, { always: !approval.code || Boolean(approval.code.always) }));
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
