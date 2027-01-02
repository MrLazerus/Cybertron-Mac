// Which model a program uses: its provider's model, or an override. The choice behind the
// "Model override" control (forms.js) and the texts of "Test this program's model". No DOM in
// here, so the tests can load it under Node (tests/test_web_model_choice.py).

import { modelOf } from './provider-presets.js';

/** Option values of the list: '' is the provider's own model, a model is PICK + its name. */
export const OTHER = 'other';
export const PICK = 'model:';

/** "x" and "x:latest" are the same model, as Ollama sees it. A port in "host:5000/x" is no tag. */
export function canonicalModel(name) {
  const text = String(name ?? '').trim();
  if (!text) return '';
  return text.slice(text.lastIndexOf('/') + 1).includes(':') ? text : `${text}:latest`;
}

export const sameModel = (a, b) => canonicalModel(a) === canonicalModel(b);

/** The entry of `models` that `name` means, or '' when the list does not have it. */
export const findModel = (models, name) => models.find((m) => m === name) || models.find((m) => sameModel(m, name)) || '';

const HINTS = {
  list: 'Normally leave this on the provider\'s model. Choose another one only if you need it here.',
  loading: 'Asking the provider which models it has…',
  text: 'Leave empty to use the provider\'s model. The provider gave no model list, so a name typed here cannot be checked.',
  none: 'Leave empty to use the provider\'s model.',
};

/**
 * What the control shows. state: {provider, models ([] = unknown), loading, value ('' = the
 * provider's model), other (the user opened the text box)}.
 * Returns {list, options: [[value, label]], selected, text, placeholder, hint, warning, inherit}.
 */
export function modelView({ provider, models, loading, value, other }) {
  const known = models.length > 0;
  const list = known || loading;
  const match = value ? findModel(models, value) : '';
  const unlisted = Boolean(known && value && !match);
  const text = !list || other || unlisted;
  const inherit = `Provider's model (${modelOf(provider) || 'none chosen yet'})`;
  const names = known ? models : value && !other ? [value] : []; // still loading: keep showing the stored one
  return {
    list,
    text,
    options: list ? [['', inherit], ...names.map((m) => [PICK + m, m]), [OTHER, 'Other…']] : [],
    selected: text ? OTHER : value ? PICK + (match || value) : '',
    placeholder: provider ? inherit : 'Provider\'s model',
    hint: !provider ? HINTS.none : known ? HINTS.list : loading ? HINTS.loading : HINTS.text,
    warning: unlisted ? `"${provider.name}" does not list a model called "${value}". The program cannot answer if the provider does not have it.` : '',
    inherit: modelOf(provider) ? `Use the provider's model (${modelOf(provider)})` : 'Use the provider\'s model',
  };
}

/**
 * The state of one "Model override" control. loadModels(providerId) → Promise<string[]>;
 * onRender() runs after every change that did not come from the caller itself.
 * Only the answer to the latest request counts, and no answer ever changes the chosen value.
 */
export function createModelChoice({ value = '', getProvider, loadModels, onRender = () => {} }) {
  let providerId = null;
  let current = String(value || '').trim();
  let other = false;
  let models = [];
  let loading = false;
  let token = 0;
  let accepted = null; // the provider + name that is stored already, or that the user confirmed
  let waiting = [];
  const provider = () => (providerId == null ? null : getProvider(providerId));
  const pair = () => JSON.stringify([providerId, current]);
  const view = () => modelView({ provider: provider(), models: provider() ? models : [], loading, value: current, other });

  function finish() {
    loading = false;
    for (const done of waiting.splice(0)) done();
    onRender();
  }

  return {
    view,
    get value() {
      return current || null;
    },
    /** Pick an option of the list. */
    pick(option) {
      if (option === OTHER) {
        other = true; // the text box opens with the name chosen so far
        return;
      }
      other = false;
      current = option.startsWith(PICK) ? option.slice(PICK.length) : '';
    },
    /** The text box was edited. It stays open, also when a list with that name arrives. */
    type(text) {
      other = true;
      current = String(text).trim();
    },
    /** The program is stored with this provider and override: show them, and ask nothing about them. */
    store(id, name) {
      current = String(name || '').trim();
      other = false;
      accepted = JSON.stringify([id, current]);
    },
    /** Use this provider and (re)load its list. The override is kept; view() warns if it is not offered. */
    async setProvider(id) {
      const next = id == null ? null : Number(id);
      if (next !== providerId) {
        providerId = next;
        models = [];
        other = false;
      }
      const mine = (token += 1);
      if (!provider()) {
        models = [];
        finish();
        return;
      }
      loading = true;
      onRender();
      let list = models; // a failed reload keeps what is known about the same provider
      try {
        list = (await loadModels(providerId)).map(String).filter(Boolean);
      } catch {
        /* the list is a help, not a requirement */
      }
      if (mine !== token) return;
      models = list;
      finish();
    },
    /** Resolves when no list is on its way any more, or after `ms`. */
    settled(ms) {
      if (!loading) return Promise.resolve();
      return new Promise((resolve) => {
        const timer = setTimeout(resolve, ms);
        waiting.push(() => {
          clearTimeout(timer);
          resolve();
        });
      });
    },
    /** True when saving needs a yes first: a name the provider does not list, not agreed to yet. */
    needsConfirm: () => Boolean(view().warning) && accepted !== pair(),
    accept() {
      accepted = pair();
    },
  };
}

/**
 * The result of POST /api/programs/{id}/model-test for the page:
 * {cls, title, checks: [[label, 'PASS' | 'FAIL', ok]], about, detail, hint}.
 */
export function modelTestView(res) {
  const ok = Boolean(res && res.ok);
  const tools = ok && Boolean(res.tools_ok);
  const model = (res && res.model) || '';
  const where = (res && res.provider_name) || '';
  const from = res && res.override ? 'this program\'s Model override' : 'the provider\'s model';
  return {
    cls: ok ? (tools ? 'is-ok' : 'is-warn') : 'is-error',
    title: ok ? (tools ? 'This program\'s model works' : 'The model answers, but cannot use tools') : 'This program\'s model does not work',
    checks: [['Reply', ok ? 'PASS' : 'FAIL', ok], ['Tool call', tools ? 'PASS' : 'FAIL', tools]],
    about: [model ? `${model} (${from})` : '', where ? `at ${where}` : '', ok ? `· ${res.latency_ms} ms` : ''].filter(Boolean).join(' '),
    detail: (res && res.detail) || '',
    hint: ok && !tools ? 'Programs need tool (function) calling. Pick a model that supports it.' : '',
  };
}
