// New program wizard (SPEC §5): name/role/colour → provider/model/approval → starting
// IDENTITY + optional brain uploads → creates the program and opens it while its desktop boots.

import { api, unwrap, errorText } from './api.js';
import { add, h, button, icon, clear, replace, bytes, dropZone, readFileText } from './dom.js';
import { avatar } from './avatars.js';
import { state, on, upsertProgram } from './store.js';
import { openModal, confirmDialog, toast } from './modal.js';
import { withInfo } from './feature-toggle.js';
import { SWITCH_INFO } from './switch-texts.js';
import { field, segmented, colorPicker, providerSelect, modelField } from './forms.js';
import { brainName, BRAIN_NAME_RE, BRAIN_ACCEPT, MAX_ZIP, ZIP_TOO_BIG, isZip, importZip, reportImports } from './views/brain.js';

const TEMPLATES = [
  { id: 'blank', label: 'Blank', text: () => '' },
  {
    id: 'research', label: 'Research analyst', role: 'Research analyst',
    text: (name, role) => `# ${name}

You are ${name}, ${role || 'a research analyst'}, working for USER on your own Linux desktop.

## How you work
- Research with the browser. Prefer primary sources; open the page, do not guess from titles.
- Keep notes in ~/notes as markdown while you work. Cite every claim with its URL.
- When sources disagree, say so and show both.
- Finish with a short written summary: what you found, how sure you are, what is still open.

## Boundaries
- Do not sign up for services or submit forms with personal data without asking USER.
- Ask before spending more than 30 minutes on a single question.
`,
  },
  {
    id: 'developer', label: 'Developer', role: 'Software developer',
    text: (name, role) => `# ${name}

You are ${name}, ${role || 'a software developer'}, working for USER on your own Linux desktop.

## How you work
- Work in ~/work. One directory per project, under git.
- Read the existing code and its tests before changing anything. Match its style.
- Run the tests after every change. Never report success you did not observe.
- Commit small, with messages that say why.

## Boundaries
- Never push, deploy or publish without USER's explicit go-ahead.
- Secrets come from environment variables listed under Resources; never print or commit them.
`,
  },
  {
    id: 'operator', label: 'Operations', role: 'Operations operator',
    text: (name, role) => `# ${name}

You are ${name}, ${role || 'an operations operator'}, working for USER on your own Linux desktop.

## How you work
- Follow the runbooks in your brain exactly. If a step fails, stop and report; do not improvise.
- Log every action with a timestamp in ~/ops/log.md.
- Check dashboards in the browser; take a screenshot when something looks wrong.
- Prefer read-only commands. Explain any command that changes a system before running it.

## Boundaries
- Production changes always need USER's approval.
- If unsure whether something is production, treat it as production.
`,
  },
  {
    id: 'assistant', label: 'Assistant', role: 'Personal assistant',
    text: (name, role) => `# ${name}

You are ${name}, ${role || 'a personal assistant'}, working for USER on your own Linux desktop.

## How you work
- Be brief. Lead with the answer or the result, then the details.
- Use the browser for anything on the web; keep files tidy in ~/Documents.
- Remember stable preferences USER tells you by writing them to memory.
- When a site needs a login or a CAPTCHA, ask USER to take control of the desktop.

## Boundaries
- Never send messages, buy anything or accept terms on USER's behalf without asking first.
`,
  },
];

const STEPS = ['Program', 'Mind', 'Brain'];
let active = null;

export function openWizard({ navigate, openSettings }) {
  if (active) return;
  let step = 0;
  let creating = false;
  let checking = false; // waiting for the model list, or for a yes to a model it does not have
  let template = 'blank';
  let identityTouched = false;
  const uploads = []; // {name, file, zip}: markdown files, and .zip archives the grid unpacks

  // --- step 1: program ---
  const preview = h('div', { class: 'wizard-preview' });
  const name = h('input', { type: 'text', maxLength: 60, placeholder: 'Scout', autocomplete: 'off', required: true });
  const role = h('input', { type: 'text', maxLength: 160, placeholder: 'Research analyst', autocomplete: 'off' });
  const color = colorPicker('cyan', renderPreview);
  const nameError = h('p', { class: 'field-error', role: 'alert' });
  function renderPreview() {
    const program = { name: name.value.trim() || 'New program', color: color.value };
    replace(preview, avatar(program, 'xl'),
      h('div', null, h('p', { class: 'preview-name', text: program.name }), h('p', { class: 'muted', text: role.value.trim() || 'No role yet' })));
  }
  name.addEventListener('input', () => {
    nameError.textContent = '';
    renderPreview();
    refreshIdentity();
  });
  role.addEventListener('input', () => {
    renderPreview();
    refreshIdentity();
  });
  const stepProgram = h('div', { class: 'wizard-step stack' },
    preview,
    field('Name', name, { hint: 'Also becomes its Linux user name (program-<name>).' }),
    nameError,
    field('Role', role, { hint: 'One line: what this program is for.' }),
    h('div', { class: 'field' }, h('span', { class: 'label', text: 'Colour' }), color.node));

  // --- step 2: mind ---
  const provider = providerSelect(null);
  const model = modelField('');
  const noProvider = h('div', { class: 'callout callout-warn', hidden: true },
    icon('warn'),
    h('div', null,
      h('p', { text: 'No LLM provider is configured yet. A program needs one to think.' }),
      button('Add a provider', { icon: 'plus', cls: 'small', onClick: () => openSettings('providers') })));
  const approval = segmented('Approval mode', [
    ['auto', 'Auto', 'The program acts without asking'],
    ['outside', 'Before anything leaves', 'You confirm each call that can send something out of Cybertron'],
    ['ask', 'Ask first', 'You confirm commands, file writes, memory changes and screen actions'],
  ], 'auto');
  provider.node.addEventListener('change', () => model.setProvider(provider.value));
  function refreshProviders() {
    provider.refresh();
    noProvider.hidden = state.providers.length > 0;
    model.setProvider(provider.value);
  }
  const offProviders = on('providers', refreshProviders);
  const internetBox = h('input', { type: 'checkbox', checked: true, 'aria-describedby': 'wizard-net-hint' });
  const internetRow = withInfo(h('label', { class: 'toggle-row' },
    h('span', { class: 'switch' }, internetBox, h('span', { class: 'switch-track' })),
    h('span', { class: 'toggle-text' },
      h('span', { class: 'toggle-title', text: 'Internet access' }),
      h('span', { class: 'hint', id: 'wizard-net-hint', text: 'Off: the firewall confines the program to its own machine from the start. You can change this later under Resources.' }))), 'Internet access', SWITCH_INFO.wizardInternet);
  const stepMind = h('div', { class: 'wizard-step stack', hidden: true },
    noProvider,
    field('LLM provider', provider.node),
    model.node,
    h('div', { class: 'field' }, h('span', { class: 'label', text: 'Approval mode' }), approval.node,
      h('p', { class: 'hint', text: 'Auto is fastest. Before anything leaves: the program works freely inside Cybertron, and you confirm each command, click and MCP call that can reach something outside. Ask first makes the program wait for you before it runs commands, writes files, changes its memory or clicks.' })),
    internetRow);

  // --- step 3: brain ---
  const identity = h('textarea', { rows: 10, class: 'mono', spellcheck: false, placeholder: 'Optional. Markdown that tells the program who it is and how to work. Saved as IDENTITY.md; you can edit it any time.' });
  identity.addEventListener('input', () => {
    identityTouched = identity.value.trim() !== '';
  });
  const templateChips = h('div', { class: 'chips', role: 'group', 'aria-label': 'Identity templates' });
  function refreshIdentity() {
    // Keep the template in step with name/role until the user edits the text by hand.
    if (identityTouched) return;
    const def = TEMPLATES.find((t) => t.id === template);
    identity.value = def.text(name.value.trim() || 'Program', role.value.trim());
  }
  for (const def of TEMPLATES) {
    add(templateChips, h('button', {
      type: 'button', class: ['chip', def.id === template ? 'is-on' : ''], dataset: { id: def.id },
      onClick: () => {
        template = def.id;
        identityTouched = false;
        if (def.role && !role.value.trim()) {
          role.value = def.role;
          renderPreview();
        }
        refreshIdentity();
        for (const chip of templateChips.children) chip.classList.toggle('is-on', chip.dataset.id === def.id);
      },
    }, h('span', { text: def.label })));
  }
  const picker = h('input', { type: 'file', accept: BRAIN_ACCEPT, multiple: true, hidden: true });
  const uploadList = h('ul', { class: 'upload-list' });
  const drop = h('div', { class: 'dropzone compact' }, icon('upload'),
    h('p', null, 'Drop ', h('code', { text: '.md' }), ' files or a ', h('code', { text: '.zip' }), ', or'),
    button('Choose files', { cls: 'small', onClick: () => picker.click() }), picker);
  function addUploads(files) {
    const rejected = [];
    for (const file of files) {
      const safe = brainName(file.name);
      if (isZip(file)) {
        if (file.size > MAX_ZIP) rejected.push(`${file.name} (${ZIP_TOO_BIG})`);
        else if (!uploads.some((u) => u.zip && u.name === file.name)) uploads.push({ name: file.name, file, zip: true });
      } else if (!safe || !BRAIN_NAME_RE.test(safe)) rejected.push(`${file.name} (bad name)`);
      else if (file.size > 1024 * 1024) rejected.push(`${file.name} (over 1 MB)`);
      else if (safe === 'IDENTITY.md') rejected.push('IDENTITY.md (use the identity box above)');
      else if (!uploads.some((u) => !u.zip && u.name === safe)) uploads.push({ name: safe, file, zip: false });
    }
    if (rejected.length) toast(`Skipped: ${rejected.join('; ')}`, { kind: 'error' });
    renderUploads();
  }
  function renderUploads() {
    clear(uploadList);
    for (const entry of uploads) {
      add(uploadList, h('li', { class: 'upload-item' }, icon('file'),
        h('span', { class: 'upload-name', text: entry.name }),
        h('span', { class: 'upload-size muted small' },
          entry.zip ? h('span', { class: 'badge badge-zip', title: 'Unpacked by the grid: markdown and text files become brain files, the program gets the archive to inspect', text: 'ZIP' }) : null,
          h('span', { text: bytes(entry.file.size) })),
        button(`Remove ${entry.name}`, { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => {
          uploads.splice(uploads.indexOf(entry), 1);
          renderUploads();
        } })));
    }
  }
  picker.addEventListener('change', () => {
    addUploads(Array.from(picker.files || []));
    picker.value = '';
  });
  dropZone(drop, addUploads);
  const reviewBox = h('input', { type: 'checkbox', checked: true });
  const reviewRow = withInfo(h('label', { class: 'toggle-row' },
    h('span', { class: 'switch' }, reviewBox, h('span', { class: 'switch-track' })),
    h('span', { class: 'toggle-text' },
      h('span', { class: 'toggle-title', text: 'Review brain structure on first start' }),
      h('span', { class: 'hint', text: 'Once its desktop is up, the program reads its brain, unpacks uploaded archives and reports how to organise the files better. It changes nothing.' }))), 'Review brain structure on first start', SWITCH_INFO.wizardReview);
  const stepBrain = h('div', { class: 'wizard-step stack', hidden: true },
    h('div', { class: 'field' }, h('span', { class: 'label', text: 'Starting identity' }), templateChips),
    identity,
    h('div', { class: 'field' }, h('span', { class: 'label', text: 'More brain files (optional)' }), drop, uploadList),
    reviewRow);

  // --- chrome ---
  const steps = [stepProgram, stepMind, stepBrain];
  const rail = h('ol', { class: 'wizard-rail' }, STEPS.map((label, index) => h('li', { class: 'rail-step', dataset: { index: String(index) } },
    h('span', { class: 'rail-num', text: String(index + 1) }), h('span', { class: 'rail-label', text: label }))));
  const errorBox = h('p', { class: 'field-error wizard-error', role: 'alert' });
  const backBtn = button('Back', { cls: 'ghost' });
  const nextBtn = button('Next', { cls: 'primary', type: 'submit' });
  const progress = h('div', { class: 'wizard-progress', hidden: true }, h('div', { class: 'spinner small' }), h('span', { class: 'progress-text' }));
  const form = h('form', { class: 'wizard', id: 'wizard-form', novalidate: true }, rail, steps, errorBox, progress);
  // The button sits in the modal footer, outside the <form>: associate it, so it is the
  // form's default button and Enter in a single-line field advances (or creates).
  nextBtn.setAttribute('form', form.id);

  function showStep() {
    steps.forEach((node, index) => {
      node.hidden = index !== step;
    });
    Array.from(rail.children).forEach((node, index) => {
      node.classList.toggle('is-current', index === step);
      node.classList.toggle('is-done', index < step);
      if (index === step) node.setAttribute('aria-current', 'step');
      else node.removeAttribute('aria-current');
    });
    backBtn.hidden = step === 0;
    replace(nextBtn, step === steps.length - 1 ? icon('bolt') : null,
      h('span', { class: 'btn-label', text: step === steps.length - 1 ? 'Create program' : 'Next' }));
    errorBox.textContent = '';
    const focusTarget = [name, provider.node, identity][step];
    if (focusTarget && !focusTarget.disabled) focusTarget.focus();
  }

  function validateStep() {
    if (step === 0) {
      const value = name.value.trim();
      if (!value) {
        nameError.textContent = 'Give the program a name.';
        name.focus();
        return false;
      }
      if (!/[A-Za-z]/.test(value)) {
        nameError.textContent = 'The name needs at least one letter (it becomes a Linux user name).';
        name.focus();
        return false;
      }
      const taken = Array.from(state.programs.values()).some((b) => b.name.toLowerCase() === value.toLowerCase());
      if (taken) {
        nameError.textContent = 'A program with that name already exists.';
        name.focus();
        return false;
      }
    }
    if (step === 1 && provider.value == null) {
      errorBox.textContent = 'Add an LLM provider first.';
      return false;
    }
    return true;
  }

  async function create() {
    creating = true;
    nextBtn.disabled = true;
    backBtn.disabled = true;
    progress.hidden = false;
    const say = (text) => {
      progress.querySelector('.progress-text').textContent = text;
    };
    say('Creating the Linux account and desktop…');
    let program;
    try {
      const res = await api.post('/api/programs', {
        name: name.value.trim(), role: role.value.trim(), color: color.value,
        provider_id: provider.value, model: model.value, approval_mode: approval.value,
        identity: identity.value.trim() ? identity.value : undefined,
        brain_review: reviewBox.checked,
        allow_internet: internetBox.checked,
      });
      program = unwrap(res, 'program');
      if (!program || program.id == null) throw new Error('The grid did not return the new program.');
    } catch (err) {
      creating = false;
      nextBtn.disabled = false;
      backBtn.disabled = false;
      progress.hidden = true;
      errorBox.textContent = errorText(err);
      return;
    }
    upsertProgram(program);
    const failed = [];
    const reports = [];
    for (const entry of uploads) {
      say(`Uploading ${entry.name}…`);
      try {
        if (entry.zip) {
          const res = await importZip(program.id, entry.file, {
            onProgress: (ratio) => say(`Uploading ${entry.name}… ${Math.round(ratio * 100)}%`),
          });
          reports.push([res, entry.name]);
        } else {
          const content = await readFileText(entry.file);
          await api.put(`/api/programs/${program.id}/brain/${encodeURIComponent(entry.name)}`, { content });
        }
      } catch (err) {
        failed.push(`${entry.name} (${errorText(err)})`);
      }
    }
    creating = false;
    modal.close();
    navigate({ view: 'program', programId: program.id, tab: 'chat' });
    toast(`${program.name} is on the grid. Its desktop is booting.`, { kind: 'ok' });
    if (program.warning) toast(`The grid reported while creating ${program.name}: ${program.warning}`, { kind: 'error', timeout: 15000 });
    reportImports(reports);
    if (failed.length) toast(`Brain files not uploaded: ${failed.join('; ')}. Add them in the Brain tab.`, { kind: 'error', timeout: 15000 });
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (creating || checking || !validateStep()) return;
    if (step > 0) {
      // Also before creating: the providers may have changed since the Mind step.
      checking = true;
      const sure = await model.confirm(nextBtn, () => active === modal);
      checking = false;
      if (active !== modal) return; // closed meanwhile
      if (!sure) {
        if (step !== 1) {
          step = 1;
          showStep();
        }
        model.focus();
        return;
      }
    }
    if (step < steps.length - 1) {
      step += 1;
      showStep();
    } else {
      create();
    }
  });
  backBtn.addEventListener('click', () => {
    if (creating || checking || step === 0) return;
    step -= 1;
    showStep();
  });

  // Esc, the X button and a backdrop click must not silently throw away typed work.
  const hasInput = () => Boolean(name.value.trim() || role.value.trim() || model.value || identityTouched || uploads.length);
  let confirming = false;
  function confirmClose() {
    if (creating) return false;
    if (!hasInput()) return true;
    if (!confirming) {
      confirming = true;
      confirmDialog({
        title: 'Discard new program?',
        message: 'What you entered for this program will be lost.',
        confirmLabel: 'Discard',
        cancelLabel: 'Keep editing',
        danger: true,
      }).then((yes) => {
        confirming = false;
        if (yes && !creating) modal.close();
      });
    }
    return false;
  }

  const modal = openModal({
    title: 'New program',
    cls: 'modal-lg wizard-modal',
    body: form,
    actions: [backBtn, nextBtn],
    guard: confirmClose,
    onClose: () => {
      offProviders();
      active = null;
    },
  });
  active = modal;
  renderPreview();
  refreshProviders();
  showStep();
}
