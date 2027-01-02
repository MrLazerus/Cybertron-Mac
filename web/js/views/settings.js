// Global settings modal (SPEC §5 "Global settings"): LLM providers, shared brain, shared
// resources (the same editor as a program's Resources tab), speech to text, storage (storage.js), Use GPU (gpu.js), audit
// log, updates (updates.js), account (change password, logout; with CYBERTRON_AUTH=none neither exists and the tab only says
// how the grid is reached).

import { api, listOf, unwrap, withQuery, errorText, setSessionKey, clearSessionKey, fetchHost, authMode } from '../api.js';
import { add, h, button, icon, clear, replace, busy, fullTime, clockTime } from '../dom.js';
import { state, scope, programList, setProviders, setSpeech } from '../store.js';
import { openModal, confirmDialog, toast, toastError } from '../modal.js';
import { handBackAll } from '../desktop.js';
import { field, parseJsonObject, segmented, nextId, commandLine } from '../forms.js';
import { PROTOCOLS, PRESET_GROUPS, NO_MODEL_HINT, localGuide, modelOf, protocolOf, protocolTexts, checkProvider } from '../provider-presets.js';
import { mountBrain } from './brain.js';
import { mountSharedResources } from './resources.js';
import { mountStorage } from './storage.js';
import { mountUpdates } from './updates.js';
import { mountGpu } from './gpu.js';
import { mountRecorder } from '../admin/recorder.js';
import { mountSnapshots } from '../admin/snapshots.js';
import { mountRules } from '../admin/rules.js';
import { mountScorecards } from '../admin/scorecards.js';
import { mountTriggers } from '../admin/triggers.js';
import { mountMachines } from '../admin/machines.js';
import { mountPhones } from '../admin/phones.js';
import { mountSuggestions } from '../admin/suggestions.js';
import { mountSecrets } from './secrets.js';
import { hostRows, pressureHint } from '../host-usage.js';
import { withInfo } from '../feature-toggle.js';
import { SWITCH_INFO } from '../switch-texts.js';
import { INSECURE_MESSAGE, NO_BROWSER_ENGINE, DEFAULT_SPEECH, recognitionClass } from '../speech-model.js';

const BLANK = { name: '', protocol: 'openai', base_url: '', model: '', has_key: false, headers: {}, verify_tls: true, vision: false, context_tokens: 64000, max_output_tokens: 8192, temperature: null, extra_body: {}, is_default: false };

export async function refreshProviders() {
  const res = await api.get('/api/providers');
  setProviders(listOf(res, 'providers'));
}

// --- providers ----------------------------------------------------------------------------

function providersTab(container) {
  const subs = scope();
  let selected = state.providers[0]?.id ?? 'new'; // provider id | 'new'
  let platform = ''; // of the grid machine; '' until GET /api/host answered
  let renderGuide = () => {}; // of the visible form
  const listEl = h('ul', { class: 'provider-list' });
  const main = h('div', { class: 'provider-main' });
  const root = h('div', { class: 'providers' },
    h('div', { class: 'provider-side' },
      listEl,
      h('div', { class: 'side-pad' }, button('Add provider', { icon: 'plus', cls: 'block', onClick: () => choose('new') }))),
    main);
  add(container, root);

  function renderList() {
    clear(listEl);
    if (!state.providers.length) add(listEl, h('li', { class: 'empty provider-none', text: 'No providers yet' }));
    for (const p of state.providers) {
      add(listEl, h('li', null, h('button', {
        type: 'button', class: ['provider-item', selected === p.id ? 'is-active' : ''], onClick: () => choose(p.id),
      },
      h('span', { class: 'provider-name' }, h('span', { text: p.name }), p.is_default ? h('span', { class: 'badge', text: 'Default' }) : null),
      h('span', { class: 'muted small mono', text: modelOf(p) || 'no model' }),
      h('span', { class: 'muted small provider-url', text: p.base_url }))));
    }
  }

  function form(provider, { listModels = false, note = '' } = {}) {
    const isNew = provider == null;
    const p = isNew ? { ...BLANK } : provider;
    const name = h('input', { type: 'text', value: p.name, placeholder: 'DeepSeek', maxLength: 80 });
    const baseUrl = h('input', { type: 'url', value: p.base_url, spellcheck: false, class: 'mono' });
    const apiKey = h('input', { type: 'password', value: '', autocomplete: 'new-password', spellcheck: false, class: 'mono' });
    const clearKey = h('input', { type: 'checkbox' });
    const modelList = h('datalist', { id: 'provider-models' });
    const model = h('input', { type: 'text', value: modelOf(p), spellcheck: false, class: 'mono', list: 'provider-models' });
    const context = h('input', { type: 'number', min: 1000, step: 1000, value: String(p.context_tokens ?? 64000) });
    const maxOut = h('input', { type: 'number', min: 16, step: 1, value: String(p.max_output_tokens ?? 8192) });
    const temperature = h('input', { type: 'number', min: 0, max: 2, step: 0.1, value: p.temperature == null ? '' : String(p.temperature), placeholder: 'provider default' });
    const verify = h('input', { type: 'checkbox', checked: p.verify_tls !== false });
    const vision = h('input', { type: 'checkbox', checked: Boolean(p.vision) });
    const isDefault = h('input', { type: 'checkbox', checked: Boolean(p.is_default) || !state.providers.length });
    const headers = h('textarea', { rows: 3, class: 'mono', spellcheck: false, placeholder: '{"X-Org": "research"}', value: p.headers && Object.keys(p.headers).length ? JSON.stringify(p.headers, null, 2) : '' });
    const extra = h('textarea', { rows: 3, class: 'mono', spellcheck: false, value: p.extra_body && Object.keys(p.extra_body).length ? JSON.stringify(p.extra_body, null, 2) : '' });
    const presetNote = h('p', { class: 'hint preset-note', hidden: true, role: 'status' });
    const result = h('div', { class: 'test-result', hidden: true, role: 'status' });
    const saveBtn = button(isNew ? 'Add provider' : 'Save', { icon: 'check', cls: 'primary', type: 'submit' });
    const testBtn = button('Test', { icon: 'bolt', cls: 'warn', title: 'Save, then send a short chat request with a tool call' });
    const modelsBtn = button('List models', { icon: 'list', cls: 'ghost small' });
    const delBtn = isNew ? null : button('Delete', { icon: 'trash', cls: 'ghost danger' });

    const check = (input, title, hint, info) => withInfo(h('label', { class: 'toggle-row' },
      h('span', { class: 'switch' }, input, h('span', { class: 'switch-track' })),
      h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: title }), hint ? h('span', { class: 'hint', text: hint }) : null)), title, info);

    // Protocol: a radio group; the hints and placeholders that depend on it follow it.
    const baseUrlField = field('Base URL', baseUrl, { hint: ' ' });
    const temperatureField = field('Temperature', temperature, { hint: ' ' });
    const extraField = field('Extra body (JSON object merged into every request)', extra, { hint: ' ' });
    const hintOf = (node) => node.querySelector('.hint');
    function applyProtocol(value) {
      const t = protocolTexts(value, { hasKey: Boolean(p.has_key) });
      hintOf(baseUrlField).textContent = t.baseUrlHint;
      baseUrl.placeholder = t.baseUrlPlaceholder;
      apiKey.placeholder = t.keyPlaceholder;
      model.placeholder = t.modelPlaceholder;
      hintOf(temperatureField).textContent = t.temperatureHint;
      hintOf(temperatureField).hidden = !t.temperatureHint;
      extra.placeholder = t.extraPlaceholder;
      hintOf(extraField).textContent = t.extraHint;
    }
    const protocol = segmented('Protocol', PROTOCOLS, protocolOf(p), applyProtocol);
    const protocolLabel = h('span', { class: 'label', id: nextId('protocol'), text: 'Protocol' });
    protocol.node.removeAttribute('aria-label');
    protocol.node.setAttribute('aria-labelledby', protocolLabel.id);
    const protocolField = h('div', { class: 'field' }, protocolLabel, protocol.node,
      h('p', { class: 'hint', text: 'How the grid talks to the endpoint. Presets set it.' }));
    applyProtocol(protocol.value);

    // The Local preset: on a Mac or Windows grid one command does it all, so that comes first.
    let guided = false; // a preset with a guide is chosen
    let guideKey = '';
    const guideBox = h('div', { class: 'local-guide', role: 'status' });
    renderGuide = () => {
      const guide = guided ? localGuide(platform, state.providers, authMode() === 'password') : null;
      const key = JSON.stringify(guide);
      if (key !== guideKey) {
        guideKey = key;
        replace(guideBox, guide ? h('div', { class: 'callout' }, icon('terminal'), h('div', null,
          h('p', { class: 'guide-title', text: guide.title }),
          h('p', { text: guide.text }),
          h('p', { text: guide.where }),
          commandLine(guide.command),
          h('p', { class: 'hint', text: guide.after }),
          h('p', { class: 'hint', text: guide.manual }))) : null);
      }
      if (guided) presetNote.hidden = Boolean(guide);
      return Boolean(guide);
    };

    const presetChips = [];
    function applyPreset(preset, group, chip) {
      const v = preset.values;
      name.value = v.name;
      protocol.value = v.protocol;
      applyProtocol(v.protocol);
      baseUrl.value = v.base_url;
      model.value = v.model;
      context.value = String(v.context_tokens);
      maxOut.value = String(v.max_output_tokens);
      vision.checked = v.vision;
      verify.checked = v.verify_tls;
      presetNote.textContent = preset.note;
      presetNote.hidden = false;
      if (preset.examples) {
        baseUrl.placeholder = preset.examples.base_url;
        model.placeholder = preset.examples.model;
      }
      guided = Boolean(preset.guided);
      const hasGuide = renderGuide();
      for (const other of presetChips) {
        other.classList.toggle('is-on', other === chip);
        other.setAttribute('aria-pressed', String(other === chip));
      }
      if (hasGuide) return; // nothing to fill in
      // A cloud service only needs its key; an endpoint of your own needs its address first.
      (group.focus === 'api_key' ? apiKey : baseUrl).focus();
      if (group.focus !== 'api_key') baseUrl.select();
    }
    const presetGroup = (group) => {
      const labelId = nextId('preset-group');
      return h('div', { class: 'preset-group', role: 'group', 'aria-labelledby': labelId },
        h('span', { class: 'preset-group-label', id: labelId },
          h('span', { text: group.label }), h('span', { class: 'preset-group-hint', text: group.hint })),
        h('div', { class: 'chips' }, group.presets.map((preset) => {
          const chip = h('button', { type: 'button', class: 'chip', 'aria-pressed': 'false', onClick: () => applyPreset(preset, group, chip) },
            h('span', { text: preset.label }));
          chip.dataset.preset = preset.id;
          presetChips.push(chip);
          return chip;
        })));
    };
    const presets = isNew ? h('div', { class: 'field' },
      h('span', { class: 'label', text: 'Start from a preset' }),
      h('div', { class: 'preset-groups' }, PRESET_GROUPS.map(presetGroup)),
      presetNote, guideBox) : null;
    // LIST MODELS turns a new provider into a saved one and shows this form in its place. What the
    // preset said (e.g. "then set the context and output tokens to that model's limits") comes along.
    const carriedNote = !isNew && note ? h('p', { class: 'hint preset-note', role: 'status', text: note }) : null;
    const noModel = !isNew && !modelOf(p) ? h('p', { class: 'hint no-model-hint', role: 'status', text: NO_MODEL_HINT }) : null;

    function collect({ draft = false } = {}) {
      const body = {
        name: name.value.trim(),
        protocol: protocol.value,
        base_url: baseUrl.value.trim(),
        model: model.value.trim(),
        headers: parseJsonObject(headers.value, 'Extra headers'),
        extra_body: parseJsonObject(extra.value, 'Extra body'),
        verify_tls: verify.checked,
        vision: vision.checked,
        context_tokens: Number(context.value),
        max_output_tokens: Number(maxOut.value),
        temperature: temperature.value.trim() === '' ? null : Number(temperature.value),
        is_default: isDefault.checked,
      };
      checkProvider(body, { draft, saved: !isNew });
      if (apiKey.value.trim()) body.api_key = apiKey.value.trim();
      else if (clearKey.checked) body.api_key = null;
      return body;
    }

    /** Save and return the provider id (null on failure; errors are toasted). */
    async function save(btn, options) {
      let body;
      try {
        body = collect(options);
      } catch (err) {
        toast(errorText(err), { kind: 'error' });
        return null;
      }
      try {
        const res = await busy(btn, () => (isNew ? api.post('/api/providers', body) : api.put(`/api/providers/${p.id}`, body)));
        const saved = unwrap(res, 'provider');
        await refreshProviders();
        return saved && saved.id != null ? saved.id : p.id ?? null;
      } catch (err) {
        toastError(err, 'Save failed');
        return null;
      }
    }

    const formEl = h('form', { class: 'provider-form stack', novalidate: true },
      h('header', { class: 'form-head' },
        h('h2', { text: isNew ? 'New provider' : p.name }),
        h('div', { class: 'form-actions' }, delBtn, testBtn, saveBtn)),
      result,
      presets,
      carriedNote,
      protocolField,
      h('div', { class: 'form-grid' },
        field('Name', name),
        baseUrlField),
      field('API key', apiKey, { hint: 'Stored on the grid VM only. Programs can never read it.' }),
      p.has_key ? check(clearKey, 'Remove the stored key', '', SWITCH_INFO.clearKey) : null,
      h('div', { class: 'field' },
        h('div', { class: 'label-row' }, h('label', { class: 'label', for: 'provider-model', text: 'Default model' }), modelsBtn),
        model, modelList, noModel),
      h('div', { class: 'form-grid three' },
        field('Context tokens', context),
        field('Max output tokens', maxOut),
        temperatureField),
      check(vision, 'Vision', 'The model accepts images: screenshots are sent to it.', SWITCH_INFO.vision),
      check(verify, 'Verify TLS certificates', 'Disable only for a trusted endpoint with a self-signed certificate.', SWITCH_INFO.verifyTls),
      check(isDefault, 'Default provider', 'Used for new programs.', SWITCH_INFO.defaultProvider),
      h('details', { class: 'advanced' },
        h('summary', { text: 'Advanced' }),
        field('Extra headers (JSON object)', headers, {
          hint: (p.header_keys && p.header_keys.length)
            ? `Stored: ${p.header_keys.join(', ')}. Values are never shown again: a blank value ("") keeps the stored one, a new value replaces it, and a name you delete is removed.`
            : 'Header values are write-only: once saved they are shown blank.',
        }),
        extraField));
    model.id = 'provider-model';

    formEl.addEventListener('submit', async (e) => {
      e.preventDefault();
      const id = await save(saveBtn);
      if (id == null) return;
      toast(isNew ? 'Provider added.' : 'Provider saved.', { kind: 'ok' });
      selected = id;
      renderList();
      show();
    });

    testBtn.dataset.act = 'test';
    testBtn.addEventListener('click', async () => {
      const id = await save(testBtn);
      if (id == null) return;
      selected = id;
      renderList();
      // A new provider now exists: show its real form so a second click cannot add it twice.
      if (isNew) show();
      runTest(id);
    });

    async function loadModels() {
      try {
        const res = await busy(modelsBtn, () => api.get(`/api/providers/${p.id}/models`));
        const models = listOf(res, 'models');
        clear(modelList);
        for (const m of models.slice(0, 500)) add(modelList, h('option', { value: String(m) }));
        toast(models.length
          ? `${models.length} models available — pick one in the model field, then press Save.`
          : 'The endpoint returned no model list. Check the API key and base URL, or type the model name by hand.', { kind: models.length ? 'ok' : 'info' });
        model.focus();
      } catch (err) {
        toastError(err, 'Could not list models');
      }
    }

    modelsBtn.title = 'Save, then ask the endpoint which models it offers';
    modelsBtn.addEventListener('click', async () => {
      // The list is asked of the saved provider, so save what the form says first (TEST does the
      // same). A provider may be saved here without a model: picking one is what the list is for.
      // An empty model field never replaces the model of a provider that already has one.
      const id = await save(modelsBtn, { draft: true });
      if (id == null) return;
      selected = id;
      renderList();
      if (!isNew) {
        if (noModel && model.value.trim()) noModel.hidden = true; // that model is stored now
        loadModels(); // in place: the field stays as the user left it
        return;
      }
      show({ listModels: true, note: presetNote.hidden ? '' : presetNote.textContent });
    });

    delBtn?.addEventListener('click', async () => {
      const users = Array.from(state.programs.values()).filter((b) => b.provider_id === p.id);
      const yes = await confirmDialog({
        title: 'Delete provider',
        message: `Delete "${p.name}"?`,
        detail: users.length ? `${users.map((b) => b.name).join(', ')} use${users.length === 1 ? 's' : ''} it and will have no provider until you pick another.` : 'No program uses it.',
        confirmLabel: 'Delete',
        danger: true,
      });
      if (!yes) return;
      try {
        await busy(delBtn, () => api.del(`/api/providers/${p.id}`));
        await refreshProviders();
        selected = state.providers[0]?.id ?? 'new';
        renderList();
        show();
        toast('Provider deleted.', { kind: 'ok' });
      } catch (err) {
        toastError(err, 'Delete failed');
      }
    });

    replace(main, formEl);
    if (listModels && !isNew) loadModels();
  }

  /** Call the saved provider and report into the visible form's result box. */
  async function runTest(id) {
    const result = main.querySelector('.test-result');
    const btn = main.querySelector('[data-act="test"]');
    if (!result) return;
    result.hidden = false;
    result.className = 'test-result is-busy';
    replace(result, h('div', { class: 'spinner small' }), h('span', { text: 'Calling the model…' }));
    if (btn) btn.disabled = true;
    try {
      const res = await api.post(`/api/providers/${id}/test`);
      if (!result.isConnected) return;
      result.className = `test-result ${res.ok ? (res.tools_ok ? 'is-ok' : 'is-warn') : 'is-error'}`;
      replace(result,
        icon(res.ok ? 'check' : 'warn'),
        h('div', null,
          h('p', { class: 'test-title', text: res.ok
            ? `Connected in ${res.latency_ms} ms · tool calling ${res.tools_ok ? 'works' : 'FAILED'}`
            : 'Connection failed' }),
          h('p', { class: 'test-detail', text: res.detail || '' }),
          res.ok && !res.tools_ok ? h('p', { class: 'hint', text: 'Programs need tool (function) calling. Pick a model or endpoint that supports it.' }) : null));
    } catch (err) {
      if (!result.isConnected) return;
      result.className = 'test-result is-error';
      replace(result, icon('warn'), h('p', { text: errorText(err) }));
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function show(options) {
    if (selected !== 'new' && !state.providers.some((p) => p.id === selected)) selected = state.providers[0]?.id ?? 'new';
    form(selected === 'new' ? null : state.providers.find((p) => p.id === selected), options);
  }
  function choose(next) {
    selected = next;
    renderList();
    show();
  }

  subs.on('providers', () => {
    renderList();
    renderGuide(); // the guided setup may just have added its provider
  });
  renderList();
  show();
  fetchHost().then((host) => {
    platform = (host && host.platform) || '';
    renderGuide();
  }).catch(() => {}); // unknown: the preset's general note stays
  return { destroy: () => subs.dispose() };
}

// --- speech to text ----------------------------------------------------------------------

const ENGINES = [
  ['browser', 'Browser', 'The browser recognises the speech itself'],
  ['provider', 'Model provider', 'The grid sends the recording to one of your providers'],
];
const BROWSER_PRIVACY = 'Chrome sends audio to Google, Edge to Microsoft, Safari to Apple, for transcription.';
const PROVIDER_PRIVACY = 'Audio goes from the grid to that provider; the API key never reaches the browser.';

/** Grid-wide: every browser of the grid uses the same choice (GET/PUT /api/settings). */
function speechTab(container) {
  const subs = scope();
  const s = state.speech;
  // Claude-protocol providers have no transcription API, so they are not offered.
  const usable = () => state.providers.filter((p) => protocolOf(p) === 'openai');
  const provider = h('select', { class: 'mono' });
  const model = h('input', { type: 'text', value: s.model, placeholder: DEFAULT_SPEECH.model, spellcheck: false, maxLength: 200, class: 'mono' });
  const language = h('input', { type: 'text', value: s.language, placeholder: 'automatic', spellcheck: false, maxLength: 35, class: 'mono' });
  const noProvider = h('p', { class: 'field-error', hidden: true, text: 'No OpenAI-compatible provider yet: add one under LLM providers (Claude providers cannot transcribe).' });
  const saveBtn = button('Save', { icon: 'check', cls: 'primary', type: 'submit' });

  function fillProviders(selected) {
    clear(provider);
    const list = usable();
    for (const p of list) add(provider, h('option', { value: String(p.id), text: `${p.name} · ${p.base_url}` }));
    provider.disabled = !list.length;
    noProvider.hidden = list.length > 0;
    if (list.some((p) => p.id === selected)) provider.value = String(selected);
  }

  const providerBlock = h('div', { class: 'stack speech-provider' },
    h('p', { class: 'hint speech-privacy' }, icon('shield'), h('span', { text: PROVIDER_PRIVACY })),
    field('Provider', provider, { hint: 'One of your OpenAI-compatible providers; its key and headers are used. It needs a speech-to-text endpoint (/audio/transcriptions).' }),
    noProvider,
    field('Model', model, { hint: `The transcription model, e.g. ${DEFAULT_SPEECH.model} (OpenAI) or whisper-large-v3 (Groq).` }));
  const browserNote = recognitionClass(window) ? null : h('p', { class: 'field-error', text: NO_BROWSER_ENGINE });
  const browserBlock = h('div', { class: 'stack speech-browser' },
    h('p', { class: 'hint speech-privacy' }, icon('shield'), h('span', { text: BROWSER_PRIVACY })),
    browserNote);
  const showEngine = (value) => {
    providerBlock.hidden = value !== 'provider';
    browserBlock.hidden = value !== 'browser';
    language.placeholder = value === 'provider' ? 'automatic' : (navigator.language || 'browser language');
  };
  const engine = segmented('Engine', ENGINES, s.engine, showEngine);
  const engineLabel = h('span', { class: 'label', id: nextId('engine'), text: 'Engine' });
  engine.node.removeAttribute('aria-label');
  engine.node.setAttribute('aria-labelledby', engineLabel.id);

  const form = h('form', { class: 'card stack speech-card', novalidate: true },
    h('h2', { text: 'Speech to text' }),
    h('p', { class: 'hint', text: 'In a program\'s chat, hold Ctrl+Space (or the microphone button) and talk. What you say goes into the message box; it is not sent until you press Enter. This choice applies to every browser of the grid.' }),
    window.isSecureContext ? null : h('p', { class: 'field-error', role: 'alert', text: `${INSECURE_MESSAGE}.` }),
    h('div', { class: 'field' }, engineLabel, engine.node),
    browserBlock,
    providerBlock,
    field('Language', language, { hint: 'A language tag such as en-US or de (two letters for Model provider). Empty: the browser\'s language (Browser) or automatic detection (Model provider).' }),
    h('div', { class: 'form-actions' }, saveBtn));
  fillProviders(s.provider_id);
  showEngine(s.engine);

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const speech = { engine: engine.value, model: model.value.trim(), language: language.value.trim() };
    if (engine.value === 'provider') {
      if (!provider.value) {
        toast('Pick the provider that transcribes (an OpenAI-compatible one).', { kind: 'error' });
        return;
      }
      speech.provider_id = Number(provider.value);
    }
    try {
      const res = await busy(saveBtn, () => api.put('/api/settings', { speech }));
      setSpeech(res && res.speech);
      toast('Speech to text saved.', { kind: 'ok' });
    } catch (err) {
      toastError(err, 'Save failed');
    }
  });

  subs.on('providers', () => fillProviders(provider.value ? Number(provider.value) : state.speech.provider_id));
  add(container, h('div', { class: 'account scroll-view' }, form));
  return { destroy: () => subs.dispose() };
}

// --- audit --------------------------------------------------------------------------------

const AUDIT_ACTIONS = [
  ['', 'Everything'], ['team', 'Teams and messages'], ['tool', 'Tool calls'], ['approval', 'Approvals'], ['program', 'Programs'], ['routine', 'Routines'],
  ['grid', 'Kill switch'], ['brain', 'Brain'], ['resources', 'Resources'], ['provider', 'Providers'], ['secrets', 'Stored secrets'], ['settings', 'Settings'], ['storage', 'Storage'], ['gpu', 'Use GPU'], ['update', 'Updates'], ['auth', 'Login'],
  ['recorder', 'Flight recorder'], ['syslog', 'Log forwarding'], ['snapshots', 'Snapshots'], ['rules', 'Rules'], ['scorecards', 'Model scorecards'],
  ['triggers', 'Triggers'], ['machines', 'Machines'], ['devices', 'Paired devices'], ['suggestions', 'Role suggestions'],
];
const AUDIT_PAGE = 200;

/** preset: {actor, action} to begin with. */
function auditTab(container, preset = {}) {
  const filter = h('input', { type: 'search', placeholder: 'Filter by actor, action or detail', 'aria-label': 'Filter audit log' });
  const who = h('select', { 'aria-label': 'Who' });
  const what = h('select', { 'aria-label': 'What' }, AUDIT_ACTIONS.map(([value, text]) => h('option', { value, text })));
  add(who, h('option', { value: '', text: 'Everybody' }), h('option', { value: 'user', text: 'You' }), h('option', { value: 'system', text: 'Cybertron' }),
    programList().map((p) => h('option', { value: `program:${p.slug}`, text: p.name })));
  who.value = preset.actor || '';
  what.value = preset.action || '';
  const body = h('div', { class: 'audit-body' });
  const olderBtn = button('Load older entries', { cls: 'ghost', onClick: () => load(true) });
  let asked = 0;
  let hasMore = false;
  const refreshBtn = button('Refresh', { icon: 'restart', cls: 'ghost', onClick: () => load() });
  let entries = [];
  let dead = false;

  function detailText(detail) {
    if (detail == null) return '';
    if (typeof detail === 'string') return detail;
    try {
      return JSON.stringify(detail);
    } catch {
      return String(detail);
    }
  }

  function render() {
    const query = filter.value.trim().toLowerCase();
    const rows = entries
      .map((e) => ({ ...e, text: detailText(e.detail) }))
      .filter((e) => !query || `${e.actor} ${e.action} ${e.text}`.toLowerCase().includes(query));
    if (!rows.length) {
      replace(body, h('div', { class: 'state-block' }, icon('list', 'big'),
        h('p', { class: 'empty', text: entries.length || who.value || what.value ? 'No entries match' : 'The audit log is empty' }),
        hasMore ? olderBtn : null));
      return;
    }
    replace(body, h('table', { class: 'audit-table' },
      h('thead', null, h('tr', null, h('th', { text: 'When' }), h('th', { text: 'Actor' }), h('th', { text: 'Action' }), h('th', { text: 'Detail' }))),
      h('tbody', null, rows.map((e) => h('tr', null,
        h('td', { class: 'audit-when', text: clockTime(e.at), title: fullTime(e.at) }),
        h('td', null, h('span', { class: ['badge', String(e.actor).startsWith('program:') ? 'badge-program' : e.actor === 'user' ? 'badge-user' : ''], text: e.actor })),
        h('td', { class: 'mono', text: e.action }),
        h('td', { class: 'audit-detail mono', text: e.text, title: e.text }))))),
      hasMore ? h('div', { class: 'audit-older' }, olderBtn) : null);
  }

  async function load(older = false) {
    if (!entries.length) replace(body, h('div', { class: 'state-block' }, h('div', { class: 'spinner' })));
    asked += 1;
    const mine = asked;
    const before = older && entries.length ? entries[entries.length - 1].id : null;
    const shown = body.querySelectorAll('tbody tr').length;
    const hadFocus = document.activeElement === olderBtn;
    refreshBtn.disabled = true;
    olderBtn.disabled = true;
    try {
      const res = await api.get(before === null && !who.value && !what.value ? '/api/audit?limit=200'
        : withQuery('/api/audit', { limit: AUDIT_PAGE, before, actor: who.value || null, action: what.value || null }));
      if (dead || mine !== asked) return;
      const fresh = listOf(res, 'entries');
      entries = before === null ? fresh : [...entries, ...fresh];
      hasMore = fresh.length === AUDIT_PAGE;
      render();
      if (before !== null && hadFocus) {            // the button moves down or goes: read on at the first older entry
        const row = body.querySelectorAll('tbody tr')[shown];
        if (row) row.tabIndex = -1;
        (row || filter).focus();
      }
    } catch (err) {
      if (dead || mine !== asked) return;
      if (before !== null) {
        toastError(err, 'Not loaded');
        return;
      }
      replace(body, h('div', { class: 'state-block is-error' }, icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(err) }),
        button('Retry', { icon: 'restart', onClick: () => load() })));
    } finally {
      refreshBtn.disabled = false;
      olderBtn.disabled = false;
    }
  }

  filter.addEventListener('input', render);
  for (const select of [who, what]) {
    select.addEventListener('change', () => {
      entries = [];
      load();
    });
  }
  add(container, h('div', { class: 'audit' },
    h('div', { class: 'audit-bar' }, h('div', { class: 'audit-filters' }, who, what, filter), refreshBtn),
    h('p', { class: 'hint', text: 'Tool calls, approvals, messages between programs, control changes and configuration changes, newest first.' }),
    body));
  load();
  return { destroy() { dead = true; } };
}

// --- account ------------------------------------------------------------------------------

const isLoopback = (addr) => /^(127\.|::1$|\[::1\]$|localhost$)/i.test(addr || '');

/** One read-only line: how this grid is protected and who can reach it. */
export function accessLine() {
  if (state.auth === 'password') return 'Access: password login';
  if (state.auth !== 'none') return 'Access: —';
  let from;
  if (isLoopback(state.bind)) from = 'the grid machine only (this computer)';
  else if (state.allowFrom.length) from = `the grid machine and ${state.allowFrom.join(', ')}`;
  else from = 'the grid machine only';
  return `Access: no login — reachable from ${from}`;
}

const HOST_POLL_MS = 10000;

/** The "Grid resources" block: fetched on mount and every 10 s until destroy(). */
function hostBlock() {
  const rowsEl = h('div', { class: 'host-meters' }, h('p', { class: 'hint', text: 'Reading…' }));
  const hintEl = h('p', { class: 'hint host-hint', hidden: true });
  const running = h('p', { class: 'hint host-running' });
  const el = h('section', { class: 'host-usage stack', 'aria-label': 'Grid resources' },
    h('h3', { text: 'Grid resources' }), rowsEl, running, hintEl);
  let timer = null;
  let dead = false;

  function meter(row) {
    const pct = row.pct == null ? 0 : Math.max(0, Math.min(100, row.pct));
    const fill = h('span', { class: 'meter-fill' });
    fill.style.width = `${pct}%`;          // CSSOM, not a style attribute (CSP)
    return h('span', { class: 'meter', role: 'meter', 'aria-label': row.label, 'aria-valuemin': '0',
      'aria-valuemax': '100', 'aria-valuenow': String(pct) }, fill);
  }

  function render(host) {
    replace(rowsEl, hostRows(host).map((row) => h('div', { class: ['host-row', row.hot ? 'is-hot' : ''] },
      h('span', { class: 'host-label', text: row.label }),
      meter(row),
      h('span', { class: 'host-text', text: row.text }))));
    const n = host && host.programs_running;
    running.textContent = n == null ? '' : `${n} program desktop${n === 1 ? '' : 's'} running`;
    const hint = pressureHint(host);
    hintEl.textContent = hint;
    hintEl.hidden = !hint;
  }

  async function load() {
    try {
      const host = await fetchHost();
      if (!dead) render(host);
    } catch {
      if (!dead) render(null);
    }
    if (!dead) timer = setTimeout(load, HOST_POLL_MS);
  }

  load();
  return { el, destroy() { dead = true; if (timer) clearTimeout(timer); timer = null; } };
}

function aboutCard(owner) {
  const host = hostBlock();
  owner.push(host);
  return h('div', { class: 'card stack' },
    h('h2', { text: 'About' }),
    h('p', { class: 'access-line', text: accessLine() }),
    h('dl', { class: 'facts' },
      h('div', null, h('dt', { text: 'Version' }), h('dd', { text: state.version || '—' })),
      h('div', null, h('dt', { text: 'Grid host' }), h('dd', { text: state.hostname || '—' })),
      h('div', null, h('dt', { text: 'Browser on the grid' }), h('dd', { text: state.browser || '—' })),
      h('div', null, h('dt', { text: 'Address' }), h('dd', null, h('code', { text: window.location.host })))),
    host.el);
}

function accountTab(container) {
  const parts = [];
  const destroy = () => { for (const part of parts.splice(0)) part.destroy(); };
  if (state.auth === 'none') {
    // No login: nothing to change and nothing to log out of.
    add(container, h('div', { class: 'account scroll-view' }, aboutCard(parts)));
    return { destroy };
  }

  const current = h('input', { type: 'password', autocomplete: 'current-password', required: true });
  const next = h('input', { type: 'password', autocomplete: 'new-password', required: true, minLength: 8 });
  const again = h('input', { type: 'password', autocomplete: 'new-password', required: true });
  const error = h('p', { class: 'field-error', role: 'alert' });
  const saveBtn = button('Change password', { icon: 'key', cls: 'primary', type: 'submit' });
  const form = h('form', { class: 'card stack account-card', novalidate: true },
    h('h2', { text: 'Change password' }),
    field('Current password', current),
    field('New password', next, { hint: 'At least 8 characters. Other signed-in browsers are signed out.' }),
    field('Repeat new password', again),
    error,
    h('div', { class: 'form-actions' }, saveBtn));
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    error.textContent = '';
    if (!current.value) error.textContent = 'Enter your current password.';
    else if (next.value.length < 8) error.textContent = 'The new password needs at least 8 characters.';
    else if (next.value !== again.value) error.textContent = 'The new passwords do not match.';
    if (error.textContent) return;
    try {
      const reply = await busy(saveBtn, () => api.post('/api/password',
        { current: current.value, password: next.value, session_key: true }, { quiet401: true }));
      // Every session was replaced, this one included: the reply carries its new key.
      setSessionKey(reply && reply.session_key);
      form.reset();
      toast('Password changed.', { kind: 'ok' });
    } catch (err) {
      error.textContent = err.status === 404
        ? 'This server build does not support changing the password from the UI.'
        : err.status === 401 || err.status === 403 ? 'The current password is wrong.' : errorText(err);
    }
  });

  const logoutBtn = button('Log out', { icon: 'logout', cls: 'warn' });
  logoutBtn.addEventListener('click', async () => {
    try {
      await busy(logoutBtn, async () => {
        // Hand back every desktop the user controls while the session still exists; after
        // logout nobody could, and the program would be locked out of its screen.
        await handBackAll();
        await api.post('/api/logout', {}, { quiet401: true });
      });
    } catch {
      /* the cookie may already be gone; leave either way */
    }
    clearSessionKey();
    window.location.replace('/login.html');
  });

  add(container, h('div', { class: 'account scroll-view' },
    form,
    h('div', { class: 'card stack' },
      h('h2', { text: 'Session' }),
      h('div', { class: 'danger-row' },
        h('div', null, h('p', { class: 'toggle-title', text: 'Log out of this browser' }),
          h('p', { class: 'hint', text: 'Programs keep running on the grid.' })),
        logoutBtn)),
    aboutCard(parts)));
  return { destroy };
}

// --- modal --------------------------------------------------------------------------------

const TABS = [
  { id: 'providers', label: 'LLM providers', mount: providersTab },
  { id: 'brain', label: 'Shared brain', mount: (c) => mountBrain(c, null) },
  { id: 'shared-resources', label: 'Shared resources', mount: mountSharedResources },
  { id: 'secrets', label: 'Stored secrets', mount: mountSecrets },
  { id: 'speech', label: 'Speech to text', mount: speechTab },
  { id: 'storage', label: 'Storage', mount: mountStorage },
  { id: 'gpu', label: 'Use GPU', mount: mountGpu },
  { id: 'recorder', label: 'Flight recorder', mount: mountRecorder },
  { id: 'snapshots', label: 'Snapshots', mount: mountSnapshots },
  { id: 'rules', label: 'Rules', mount: mountRules },
  { id: 'scorecards', label: 'Model scorecards', mount: mountScorecards },
  { id: 'triggers', label: 'Triggers', mount: mountTriggers },
  { id: 'machines', label: 'Machines', mount: mountMachines },
  { id: 'phones', label: 'Phones', mount: mountPhones },
  { id: 'suggestions', label: 'Role suggestions', mount: mountSuggestions },
  { id: 'audit', label: 'Audit log', mount: auditTab },
  { id: 'updates', label: 'Updates', mount: mountUpdates },
  { id: 'account', label: () => (state.auth === 'none' ? 'About' : 'Account'), mount: accountTab },
];

let openInstance = null;

/** preset goes to the tab, such as {action: 'team'} for the audit log. */
export function openSettings(initial = 'providers', preset = undefined) {
  if (openInstance) {
    openInstance.show(initial, preset);
    return;
  }
  let current = null;
  const body = h('div', { class: 'settings-body' });
  const nav = h('nav', { class: 'tabs settings-tabs', 'aria-label': 'Settings sections' });
  const buttons = new Map();

  async function show(id, given = undefined) {
    const def = TABS.find((t) => t.id === id) || TABS[0];
    if (current && current.id === def.id) return;
    if (current && current.view.canLeave && !(await current.view.canLeave())) return;
    if (current) current.view.destroy();
    clear(body);
    for (const [key, btn] of buttons) {
      btn.classList.toggle('is-active', key === def.id);
      btn.setAttribute('aria-pressed', String(key === def.id));
      if (key === def.id && btn.isConnected) btn.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
    body.className = `settings-body settings-${def.id}`;
    current = { id: def.id, view: def.mount(body, given) };
  }

  for (const tab of TABS) {
    const label = typeof tab.label === 'function' ? tab.label() : tab.label;
    const btn = h('button', { type: 'button', class: 'tab', text: label, onClick: () => show(tab.id) });
    buttons.set(tab.id, btn);
    add(nav, btn);
  }

  let closing = false;
  const modal = openModal({
    title: 'Settings',
    cls: 'modal-xl settings-modal',
    body: [nav, body],
    guard: () => {
      // Unsaved shared-brain or shared-resource edits: ask first, then close for real.
      if (closing || !current || !current.view.canLeave) return true;
      Promise.resolve(current.view.canLeave()).then((ok) => {
        if (ok) {
          closing = true;
          modal.close();
        }
      });
      return false;
    },
    onClose: () => {
      if (current) current.view.destroy();
      openInstance = null;
    },
  });
  openInstance = { show };
  show(initial, preset);
}
