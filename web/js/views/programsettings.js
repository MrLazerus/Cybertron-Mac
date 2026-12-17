// Program settings tab (SPEC §5 "Program settings"): identity, model, approvals, limits,
// desktop power, reset, delete.

import { api } from '../api.js';
import { add, h, button, icon, replace, busy, fullTime } from '../dom.js';
import { state, getProgram, scope, removeProgram, upsertProgram } from '../store.js';
import { avatar, squarePicture, uploadAvatar, AVATAR_ACCEPT, AVATAR_SIZE } from '../avatars.js';
import { dropTimeline } from '../messages.js';
import { confirmDialog, promptDialog, toast, toastError } from '../modal.js';
import { field, segmented, colorPicker, providerSelect, modelInput } from '../forms.js';
import { toolLabel } from '../tools.js';

export function mountProgramSettings(container, programId, ctx) {
  const subs = scope();
  const id = Number(programId);
  const program = getProgram(id);
  let dirty = false;
  // The always-allow list belongs to the server: "Always allow" on an approval card (topbar
  // popover, chat, another tab) adds to it at any time. The form only records which tools the
  // user removed here, so saving other fields never writes back a stale copy of the list.
  const removed = new Set();
  const serverAllowed = () => {
    const list = getProgram(id)?.allowed_tools;
    return Array.isArray(list) ? list : [];
  };
  const shownAllowed = () => serverAllowed().filter((tool) => !removed.has(tool));

  const saveBtn = button('Save changes', { icon: 'check', cls: 'primary', type: 'submit' });
  saveBtn.disabled = true;
  let editCount = 0;
  const mark = () => {
    dirty = true;
    editCount += 1;
    saveBtn.disabled = false;
  };

  const name = h('input', { type: 'text', value: program?.name || '', maxLength: 60, required: true, onInput: mark });
  const role = h('input', { type: 'text', value: program?.role || '', maxLength: 160, placeholder: 'Research analyst', onInput: mark });
  const color = colorPicker(program?.color, mark);
  const provider = providerSelect(program?.provider_id);
  const model = modelInput(program?.model || '');
  model.input.addEventListener('input', mark);
  provider.node.addEventListener('change', () => {
    mark();
    model.setProvider(provider.value);
  });
  model.setProvider(provider.value);
  const approval = segmented('Approval mode', [
    ['auto', 'Auto', 'The program acts without asking'],
    ['ask', 'Ask first', 'You confirm commands, file writes, memory changes and screen actions'],
  ], program?.approval_mode === 'ask' ? 'ask' : 'auto', () => {
    mark();
    renderAllowed();
  });
  const maxSteps = h('input', { type: 'number', min: 1, max: 1000, step: 1, value: String(program?.max_steps ?? 80), onInput: mark });
  const allowedBox = h('div', { class: 'allowed-box' });

  function renderAllowed() {
    allowedBox.hidden = approval.value !== 'ask';
    const allowed = shownAllowed();
    replace(allowedBox,
      h('span', { class: 'label', text: 'Always allowed tools' }),
      allowed.length
        ? h('div', { class: 'chips' }, allowed.map((tool) => h('span', { class: 'chip chip-removable' },
          h('span', { text: toolLabel(tool) }),
          button(`Stop always allowing ${tool}`, { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => {
            removed.add(tool);
            mark();
            renderAllowed();
          } }))))
        : h('p', { class: 'hint', text: 'None yet. Choose ALWAYS ALLOW on an approval card to add a tool here.' }));
  }
  renderAllowed();

  // Picture: saved at once (not with "Save changes"); the browser makes the 128 px square.
  const picPreview = h('span', { class: 'picture-preview' });
  const picker = h('input', { type: 'file', accept: AVATAR_ACCEPT, hidden: true, tabIndex: -1, 'aria-hidden': 'true' });
  const picUploadBtn = button('Upload picture', { icon: 'image', onClick: () => picker.click() });
  const picRemoveBtn = button('Remove', { icon: 'trash', cls: 'ghost' });
  let picKey = null;
  function refreshPicture() {
    const now = getProgram(id);
    if (!now) return;
    const key = `${now.name}\n${now.color}\n${now.avatar_version || ''}`;
    if (key === picKey) return;
    picKey = key;
    replace(picPreview, avatar(now, 'xl'));
    picRemoveBtn.hidden = !now.avatar_version;
    picUploadBtn.querySelector('.btn-label').textContent = now.avatar_version ? 'Change picture' : 'Upload picture';
  }
  picker.addEventListener('change', async () => {
    const file = picker.files && picker.files[0];
    picker.value = '';
    if (!file) return;
    try {
      await busy(picUploadBtn, async () => {
        const updated = await uploadAvatar(id, await squarePicture(file));
        if (updated) upsertProgram(updated);
      });
      refreshPicture();
      toast('Picture saved.', { kind: 'ok' });
    } catch (err) {
      toastError(err, 'Picture not saved');
    }
  });
  picRemoveBtn.addEventListener('click', async () => {
    try {
      const res = await busy(picRemoveBtn, () => api.del(`/api/programs/${id}/avatar`));
      if (res && res.program) upsertProgram(res.program);
      refreshPicture();
      toast('Picture removed; the initials are shown again.', { kind: 'ok' });
    } catch (err) {
      toastError(err, 'Remove failed');
    }
  });

  const desktopState = h('span', { class: 'desktop-state' });
  const startBtn = button('Start', { icon: 'power' });
  const stopBtn = button('Stop', { icon: 'stop', cls: 'ghost' });
  const restartBtn = button('Restart', { icon: 'restart', cls: 'ghost' });

  function refreshDesktop() {
    const now = getProgram(id);
    if (!now) return;
    desktopState.textContent = `${String(now.desktop || 'stopped').toUpperCase()}${now.display != null ? ` · display :${now.display}` : ''}`;
    desktopState.className = `desktop-state ds-${now.desktop || 'stopped'}`;
    startBtn.hidden = now.desktop === 'running' || now.desktop === 'starting';
    stopBtn.hidden = now.desktop === 'stopped';
    restartBtn.hidden = now.desktop === 'stopped';
  }
  async function desktop(action, btn) {
    try {
      await busy(btn, () => api.post(`/api/programs/${id}/desktop`, { action }));
    } catch (err) {
      toastError(err, `Desktop ${action} failed`);
    }
  }
  startBtn.addEventListener('click', () => desktop('start', startBtn));
  restartBtn.addEventListener('click', () => desktop('restart', restartBtn));
  stopBtn.addEventListener('click', async () => {
    const yes = await confirmDialog({
      title: 'Stop desktop',
      message: `Power down ${getProgram(id)?.name || 'this program'}'s desktop?`,
      detail: 'Its windows and running commands are closed. The program cannot use tools until the desktop is started again.',
      confirmLabel: 'Stop desktop',
      danger: true,
    });
    if (yes) desktop('stop', stopBtn);
  });

  const form = h('form', { class: 'card settings-card stack', novalidate: true },
    h('h2', { text: 'Identity' }),
    h('div', { class: 'form-grid' },
      field('Name', name),
      field('Role', role, { hint: 'One line the program sees as its job description.' })),
    h('div', { class: 'field' }, h('span', { class: 'label', text: 'Colour' }), color.node),
    h('div', { class: 'field' }, h('span', { class: 'label', text: 'Picture' }),
      h('div', { class: 'picture-row' }, picPreview,
        h('div', { class: 'picture-actions' },
          h('div', { class: 'picture-buttons' }, picUploadBtn, picRemoveBtn, picker),
          h('p', { class: 'hint', text: `Shown instead of the initials everywhere. Any picture works: it is cropped to the centre square and stored at ${AVATAR_SIZE}×${AVATAR_SIZE} px. Saved at once.` })))),
    h('h2', { text: 'Model' }),
    h('div', { class: 'form-grid' },
      field('Provider', provider.node, { hint: state.providers.length ? '' : 'Add an LLM provider in Settings first.' }),
      field('Model override', model.node, { hint: 'Leave empty to use the provider\'s default model.' })),
    h('h2', { text: 'Autonomy' }),
    h('div', { class: 'field' }, h('span', { class: 'label', text: 'Approval mode' }), approval.node,
      h('p', { class: 'hint', text: 'Ask first: shell commands, file writes, memory changes and clicks wait for your approval. Reading the screen and files never needs approval.' })),
    allowedBox,
    field('Max steps per run', maxSteps, { hint: 'The run stops with a notice after this many model calls.', cls: 'narrow' }),
    h('div', { class: 'form-actions' }, saveBtn));

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const steps = Number(maxSteps.value);
    if (!name.value.trim()) {
      toast('The program needs a name.', { kind: 'error' });
      name.focus();
      return;
    }
    if (!Number.isInteger(steps) || steps < 1 || steps > 1000) {
      toast('Max steps must be a whole number between 1 and 1000.', { kind: 'error' });
      maxSteps.focus();
      return;
    }
    const body = {
      name: name.value.trim(), role: role.value.trim(), color: color.value,
      model: model.value, approval_mode: approval.value, max_steps: steps,
    };
    // Only touch the allow-list when the user removed something, and then send the server's
    // current list minus those removals (not the list as it was when the form was opened).
    const dropping = Array.from(removed);
    if (dropping.length) body.allowed_tools = shownAllowed();
    if (provider.value != null) body.provider_id = provider.value;
    const edits = editCount;
    try {
      await busy(saveBtn, () => api.put(`/api/programs/${id}`, body));
      for (const tool of dropping) removed.delete(tool);
      renderAllowed();
      // Anything edited while the request was in flight is still unsaved.
      if (editCount === edits) {
        dirty = false;
        saveBtn.disabled = true;
      }
      toast('Program settings saved.', { kind: 'ok' });
    } catch (err) {
      toastError(err, 'Save failed');
    }
  });

  const resetBtn = button('Reset conversation', { icon: 'reset', cls: 'warn' });
  resetBtn.addEventListener('click', async () => {
    const yes = await confirmDialog({
      title: 'Reset conversation',
      message: `Start a new conversation with ${getProgram(id)?.name || 'this program'}?`,
      detail: 'The message history is cleared and any current run stops. Brain files, memory, resources and files on the desktop are kept.',
      confirmLabel: 'Reset',
      danger: true,
    });
    if (!yes) return;
    try {
      await busy(resetBtn, () => api.post(`/api/programs/${id}/reset`));
      dropTimeline(id);
      toast('Conversation reset.', { kind: 'ok' });
    } catch (err) {
      toastError(err, 'Reset failed');
    }
  });

  const deleteBtn = button('Delete program', { icon: 'trash', cls: 'danger' });
  deleteBtn.addEventListener('click', async () => {
    const now = getProgram(id);
    if (!now) return;
    const typed = await promptDialog({
      title: 'Derez program',
      message: `This deletes ${now.name}: its Linux account, home folder, desktop, browser profile, brain, memory and history. It cannot be undone.`,
      label: `Type ${now.name} to confirm`,
      match: now.name,
      confirmLabel: 'Delete forever',
      danger: true,
    });
    if (typed == null) return;
    try {
      await busy(deleteBtn, () => api.del(`/api/programs/${id}`));
      dirty = false;
      toast(`${now.name} was deleted.`, { kind: 'ok' });
      removeProgram(id); // the SSE event does the same; this makes the UI move on at once
      ctx.navigate({ view: 'program', programId: null, tab: 'chat' });
    } catch (err) {
      toastError(err, 'Delete failed');
    }
  });

  const facts = h('dl', { class: 'facts' });
  function refreshFacts() {
    const now = getProgram(id);
    if (!now) return;
    replace(facts,
      h('div', null, h('dt', { text: 'Linux user' }), h('dd', null, h('code', { text: `program-${now.slug}` }))),
      h('div', null, h('dt', { text: 'Home' }), h('dd', null, h('code', { text: `/home/program-${now.slug}` }))),
      h('div', null, h('dt', { text: 'Created' }), h('dd', { text: fullTime(now.created_at) || '—' })),
      h('div', null, h('dt', { text: 'Browser' }), h('dd', { text: state.browser || '—' })));
  }

  const root = h('section', { class: 'program-settings scroll-view' },
    h('div', { class: 'view-inner' },
      form,
      h('div', { class: 'card stack' },
        h('h2', { text: 'Desktop' }),
        h('div', { class: 'desktop-row' }, icon('monitor'), desktopState, h('span', { class: 'spacer' }), startBtn, restartBtn, stopBtn),
        facts),
      h('div', { class: 'card stack danger-zone' },
        h('h2', { text: 'Danger zone' }),
        h('div', { class: 'danger-row' },
          h('div', null, h('p', { class: 'toggle-title', text: 'Reset conversation' }), h('p', { class: 'hint', text: 'Clear the chat history and start fresh. The brain is kept.' })),
          resetBtn),
        h('div', { class: 'danger-row' },
          h('div', null, h('p', { class: 'toggle-title', text: 'Delete program' }), h('p', { class: 'hint', text: 'Remove the program and everything on its computer.' })),
          deleteBtn))));
  add(container, root);

  subs.on('program', (updated) => {
    if (updated.id !== id) return;
    refreshDesktop();
    refreshFacts();
    refreshPicture();
    // "Always allow" from an approval card changes the list while this tab is open.
    // The chips follow the server even while other fields are being edited.
    renderAllowed();
  });
  subs.on('providers', () => {
    provider.refresh();
    model.setProvider(provider.value);
  });
  const beforeUnload = (e) => {
    if (dirty) {
      e.preventDefault();
      e.returnValue = '';
    }
  };
  window.addEventListener('beforeunload', beforeUnload);
  refreshDesktop();
  refreshFacts();
  refreshPicture();

  return {
    canLeave() {
      if (!dirty) return true;
      return confirmDialog({
        title: 'Unsaved changes',
        message: 'Discard your changes to this program\'s settings?',
        confirmLabel: 'Discard',
        cancelLabel: 'Keep editing',
        danger: true,
      });
    },
    destroy() {
      subs.dispose();
      window.removeEventListener('beforeunload', beforeUnload);
      root.remove();
    },
  };
}
