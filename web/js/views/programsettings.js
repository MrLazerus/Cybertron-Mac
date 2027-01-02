// Program settings tab (SPEC §5 "Program settings"): identity, model, approvals, limits,
// desktop power, reset, delete.

import { api, listOf, unwrap, errorText } from '../api.js';
import { add, h, button, icon, replace, busy, fullTime } from '../dom.js';
import { state, getProgram, getProvider, defaultProvider, scope, removeProgram, upsertProgram } from '../store.js';
import { avatar, squarePicture, uploadAvatar, AVATAR_ACCEPT, AVATAR_SIZE } from '../avatars.js';
import { dropTimeline } from '../messages.js';
import { confirmDialog, promptDialog, toast, toastError } from '../modal.js';
import { field, segmented, colorPicker, providerSelect, modelField } from '../forms.js';
import { modelTestView } from '../model-choice.js';
import { PAGE_TOOLS, toolLabel } from '../tools.js';
import { heavyCodingCard } from '../code-switch.js';
import { grantResource } from '../secrets-model.js';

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
  let saving = false;
  let gone = false; // the tab was left
  const mark = () => {
    dirty = true;
    editCount += 1;
    saveBtn.disabled = false;
    refreshTest();
  };

  const name = h('input', { type: 'text', value: program?.name || '', maxLength: 60, required: true, onInput: mark });
  const role = h('input', { type: 'text', value: program?.role || '', maxLength: 160, placeholder: 'Research analyst', onInput: mark });
  const color = colorPicker(program?.color, mark);
  const provider = providerSelect(program?.provider_id);
  // Provider and override can change while this tab is open (another tab, the local model setup).
  // The form follows until the user edits one of them, and only sends them when they were edited.
  let modelEdited = false;
  const markModel = () => {
    modelEdited = true;
    clearTest();
    mark();
  };
  const model = modelField(program?.model || '', { onChange: markModel });
  const storedModel = () => {
    const now = getProgram(id);
    return JSON.stringify([now?.provider_id ?? null, now?.model || '']);
  };
  let shownModel = storedModel();
  provider.node.addEventListener('change', () => {
    markModel();
    model.setProvider(provider.value);
  });
  model.store(program?.provider_id ?? null, program?.model);
  model.setProvider(provider.value);
  function followModel() {
    if (modelEdited || shownModel === storedModel()) return;
    shownModel = storedModel();
    const now = getProgram(id);
    provider.value = now?.provider_id;
    model.store(now?.provider_id ?? null, now?.model);
    model.setProvider(provider.value);
    clearTest();
  }

  // The test runs on the server with what is saved, exactly as a message would.
  const testBtn = button('Test this program\'s model', { icon: 'bolt', cls: 'warn' });
  const testHint = h('p', { class: 'hint', id: 'model-test-hint' });
  testBtn.setAttribute('aria-describedby', testHint.id);
  const testResult = h('div', { class: 'test-result', hidden: true, role: 'status' });
  let testing = 0; // the running test; 0: none
  let testSeq = 0;
  // The provider as it is stored now: a test result says nothing about a changed one.
  const usedProvider = () => JSON.stringify(getProvider(getProgram(id)?.provider_id) || defaultProvider());
  let testedProvider = '';
  function refreshTest() {
    testBtn.disabled = dirty || testing > 0;
    testBtn.classList.toggle('is-busy', testing > 0);
    testHint.textContent = dirty
      ? 'Save your changes first: the test uses the saved settings.'
      : 'Asks for a short reply and a tool call, with the model this program really uses. Nothing is added to the chat.';
  }
  function clearTest() {
    testing = 0;
    testResult.hidden = true;
    replace(testResult);
    refreshTest();
  }
  testBtn.addEventListener('click', async () => {
    if (testBtn.disabled) return;
    const mine = (testing = testSeq += 1);
    testedProvider = usedProvider();
    refreshTest();
    testResult.hidden = false;
    testResult.className = 'test-result is-busy';
    replace(testResult, h('div', { class: 'spinner small' }), h('span', { text: 'Calling the model… A local model can take a few minutes to load.' }));
    let view;
    try {
      view = modelTestView(await api.post(`/api/programs/${id}/model-test`));
    } catch (err) {
      view = { cls: 'is-error', title: 'The test could not run', checks: [], about: '', detail: errorText(err), hint: '' };
    }
    if (mine !== testing) return; // the model was changed meanwhile, or the tab was left
    testing = 0;
    refreshTest();
    testResult.className = `test-result ${view.cls}`;
    replace(testResult, icon(view.cls === 'is-ok' ? 'check' : 'warn'),
      h('div', null,
        h('p', { class: 'test-title', text: view.title }),
        view.checks.length ? h('ul', { class: 'test-checks' }, view.checks.map(([label, verdict, ok]) => h('li', null,
          h('span', { text: `${label}: ` }), h('strong', { class: ok ? 'ok-text' : 'error-text', text: verdict })))) : null,
        view.about ? h('p', { class: 'hint', text: view.about }) : null,
        view.detail ? h('p', { class: 'test-detail', text: view.detail }) : null,
        view.hint ? h('p', { class: 'hint', text: view.hint }) : null));
  });
  refreshTest();
  // A program of a team template never acts without asking; the server refuses it, too.
  const ofTemplate = Boolean(program?.template);
  const modes = [
    ['auto', 'Auto', 'The program acts without asking'],
    ['outside', 'Before anything leaves', 'You confirm each call that can send something out of Cybertron'],
    ['ask', 'Ask first', 'You confirm commands, file writes, memory changes and screen actions'],
  ].filter(([mode]) => mode !== 'auto' || !ofTemplate);
  const currentMode = modes.some(([mode]) => mode === program?.approval_mode) ? program.approval_mode : modes[0][0];
  const approval = segmented('Approval mode', modes, currentMode, () => {
    mark();
    renderAllowed();
  });
  const maxSteps = h('input', { type: 'number', min: 1, max: 1000, step: 1, value: String(program?.max_steps ?? 80), onInput: mark });
  const resourceNames = new Map(); // of the resources in "Always allowed tools"
  const allowedBox = h('div', { class: 'allowed-box' });

  function renderAllowed() {
    allowedBox.hidden = approval.value === 'auto';
    const outside = approval.value === 'outside';
    const allowed = shownAllowed().filter((tool) => !outside || PAGE_TOOLS.includes(tool));
    replace(allowedBox,
      h('span', { class: 'label', text: 'Always allowed tools' }),
      allowed.length
        ? h('div', { class: 'chips' }, allowed.map((tool) => h('span', { class: 'chip chip-removable' },
          h('span', { text: `${toolLabel(tool)}${grantResource(tool) == null ? '' : ` · ${resourceNames.get(grantResource(tool)) || `resource ${grantResource(tool)}`}`}` }),
          button(`Stop always allowing ${tool}`, { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => {
            removed.add(tool);
            mark();
            renderAllowed();
          } }))))
        : h('p', { class: 'hint', text: outside
          ? 'None yet. Only opening web pages can be always allowed. An address can carry information to the site it belongs to, so leave it out if you want to see each one.'
          : 'None yet. Choose ALWAYS ALLOW on an approval card to add a tool here.' }),
      outside && shownAllowed().length > allowed.length
        ? h('p', { class: 'hint', text: 'The other tools you have always allowed are taken off this list when you save.' }) : null);
  }
  renderAllowed();
  if (shownAllowed().some((tool) => grantResource(tool) != null)) {
    api.get(`/api/programs/${id}/resources`).then((res) => {
      for (const one of [...listOf(res, 'resources'), ...listOf(res, 'shared')]) resourceNames.set(one.id, one.name);
      renderAllowed();
    }).catch(() => {}); // then it says the number
  }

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
      model.node),
    h('div', { class: 'model-test' }, testBtn, testHint),
    testResult,
    h('h2', { text: 'Autonomy' }),
    h('div', { class: 'field' }, h('span', { class: 'label', text: 'Approval mode' }), approval.node,
      h('p', { class: 'hint', text: 'Before anything leaves: with internet, local network or administrator rights, each command, click and typed text waits for your approval, and MCP tools always do. Memory and messages to other programs do not, and neither do files, except those the computer runs or reads by itself. Commands that are already running in the background go on. A program that is cut off needs no cards for commands, so changing it to Ask first restarts its desktop.' }),
      h('p', { class: 'hint', text: 'Ask first: shell commands, file writes, memory changes and clicks wait for your approval. Reading the screen and files never needs approval.' }),
      ofTemplate ? h('p', { class: 'hint', text: 'This program was made from a team template, so it cannot act without asking.' }) : null),
    allowedBox,
    field('Max steps per run', maxSteps, { hint: 'The run stops with a notice after this many model calls.', cls: 'narrow' }),
    h('div', { class: 'form-actions' }, saveBtn));

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (saving) return;
    saving = true;
    try {
      await save();
    } finally {
      saving = false;
    }
  });
  async function save() {
    // This can wait for the model list or an answer, so it comes first: the fields are read after
    // it, and nothing is saved for a form that was left meanwhile.
    const sure = !modelEdited || await model.confirm(saveBtn, () => !gone);
    if (gone) return;
    if (!sure) {
      model.focus();
      return;
    }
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
      approval_mode: approval.value, max_steps: steps,
    };
    if (modelEdited) body.model = model.value;
    // Only touch the allow-list when the user removed something, and then send the server's
    // current list minus those removals (not the list as it was when the form was opened).
    const dropping = Array.from(removed);
    if (dropping.length) body.allowed_tools = shownAllowed();
    if (provider.value != null && (modelEdited || getProgram(id)?.provider_id == null)) body.provider_id = provider.value;
    const edits = editCount;
    try {
      const saved = unwrap(await busy(saveBtn, () => api.put(`/api/programs/${id}`, body)), 'program');
      if (saved && saved.id === id) upsertProgram(saved); // the live event may arrive later
      for (const tool of dropping) removed.delete(tool);
      renderAllowed();
      // Anything edited while the request was in flight is still unsaved.
      if (editCount === edits) {
        dirty = false;
        modelEdited = false;
        saveBtn.disabled = true;
        followModel();
        clearTest();
      }
      toast('Program settings saved.', { kind: 'ok' });
    } catch (err) {
      toastError(err, 'Save failed');
    }
  }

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
      message: `This deletes ${now.name}: its Linux account, home folder, desktop, browser profile, brain, memory and history. It cannot be undone. What other programs have read from it stays with them, and is no longer checked when they pass it on.`,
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
      heavyCodingCard(id, subs, () => getProgram(id)?.name || 'this program'),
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
    followModel();
  });
  subs.on('providers', () => {
    if (modelEdited) provider.refresh();
    else provider.value = getProgram(id)?.provider_id; // it may only be listed now
    model.setProvider(provider.value);
    if (testedProvider !== usedProvider()) clearTest();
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
      gone = true;
      testing = 0;
      subs.dispose();
      window.removeEventListener('beforeunload', beforeUnload);
      root.remove();
    },
  };
}
