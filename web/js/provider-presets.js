// Provider presets, protocols and form rules for Settings → LLM providers. No DOM in here, so
// the tests can load it under Node (tests/test_web_providers.py).

/** The two wire protocols a provider can speak (SPEC "Provider protocols"): [value, label, title]. */
export const PROTOCOLS = [
  ['openai', 'OpenAI-compatible', 'Chat Completions API: DeepSeek, OpenAI, vLLM, LiteLLM, Ollama, LM Studio…'],
  ['anthropic', 'Claude (Anthropic)', 'Anthropic Messages API: Claude models'],
];

export const ANTHROPIC_BASE_URL = 'https://api.anthropic.com';

/**
 * Stored as the model of a provider that was saved through LIST MODELS before a model was
 * chosen (the server refuses an empty model). The form shows it as an empty model field.
 */
export const MODEL_UNSET = 'choose-a-model';

/** The model a provider really has: '' while only the MODEL_UNSET placeholder is stored. */
export const modelOf = (provider) => {
  const model = provider && typeof provider.model === 'string' ? provider.model.trim() : '';
  return model === MODEL_UNSET ? '' : model;
};

/** Shown in the form of a provider that was saved without a model. */
export const NO_MODEL_HINT = 'No model is chosen yet. Programs cannot use this provider until you pick one here and press Save.';

/**
 * Presets in the two groups the form shows. `focus` is the field the user has to fill in next:
 * the API key for a cloud service, the base URL for an endpoint of their own. `examples` are shown
 * as placeholders only, never filled in. `guided`: localGuide() knows a better way on some grids.
 */
export const PRESET_GROUPS = [
  {
    id: 'cloud', label: 'Cloud', hint: 'paste an API key', focus: 'api_key',
    presets: [
      {
        id: 'deepseek', label: 'DeepSeek',
        values: { name: 'DeepSeek', protocol: 'openai', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat', context_tokens: 64000, max_output_tokens: 8192, vision: false, verify_tls: true },
        note: 'Paste your DeepSeek API key. Use deepseek-reasoner for the thinking model.',
      },
      {
        id: 'claude', label: 'Claude',
        values: { name: 'Claude', protocol: 'anthropic', base_url: ANTHROPIC_BASE_URL, model: 'claude-opus-5-5', context_tokens: 1000000, max_output_tokens: 64000, vision: true, verify_tls: true },
        note: 'Paste your API key from the Claude Console. Other models: claude-fable-5-2 (most capable), claude-sonnet-5-5 and claude-haiku-5-5 (cheaper and faster). All of them have a 1,000,000-token context and can write up to 128,000 output tokens; the output limit includes the model\'s thinking.',
      },
      {
        id: 'openai', label: 'OpenAI',
        values: { name: 'OpenAI', protocol: 'openai', base_url: 'https://api.openai.com/v1', model: '', context_tokens: 64000, max_output_tokens: 8192, vision: true, verify_tls: true },
        note: 'Paste your OpenAI API key, then press LIST MODELS and pick a model: that saves the provider and asks OpenAI what your key can use. Then set the context and output tokens to that model\'s limits; the numbers filled in here are only cautious defaults.',
      },
    ],
  },
  {
    id: 'own', label: 'Your own', hint: 'enter a URL', focus: 'base_url',
    presets: [
      {
        id: 'corporate', label: 'Corporate',
        values: { name: 'Corporate', protocol: 'openai', base_url: 'https://llm.example.internal/v1', model: '', context_tokens: 32000, max_output_tokens: 4096, vision: false, verify_tls: true },
        note: 'An OpenAI-compatible server or gateway in your company network (vLLM, TGI, LiteLLM…). Set the base URL ending in /v1, then type the served model name or press LIST MODELS to see what the endpoint offers. Turn off TLS verification only for a self-signed internal certificate. For a gateway that speaks the Claude API, switch the protocol.',
      },
      {
        id: 'local', label: 'Local',
        values: { name: 'Local', protocol: 'openai', base_url: '', model: '', context_tokens: 8192, max_output_tokens: 2048, vision: false, verify_tls: true },
        examples: { base_url: 'e.g. http://192.168.1.20:11434/v1', model: 'e.g. qwen3:8b' },
        guided: true,
        note: 'A model server on your own machine: Ollama, LM Studio, vLLM. Enter that machine\'s address with its port (11434 is Ollama\'s) and /v1 at the end; it must listen on the network (Ollama: OLLAMA_HOST=0.0.0.0). No API key needed. Then press LIST MODELS and pick one of the models it has.',
      },
    ],
  },
];

export const PRESETS = PRESET_GROUPS.flatMap((group) => group.presets.map((preset) => ({ ...preset, group: group.id, focus: group.focus })));

// How each kind of grid reaches the Ollama of the computer it runs on, set up by one command.
const LOCAL_GUIDES = {
  lima: {
    computer: 'this Mac',
    command: '~/.cybertron/bin/cybertron local-llm',
    where: 'Run this one command in Terminal on the Mac:',
    network: 'Ollama does not need to listen on the network.',
    hosts: ['127.0.0.1', 'localhost'],
  },
  wsl: {
    computer: 'this PC',
    command: 'powershell -ExecutionPolicy Bypass -File .\\windows\\Setup-LocalLLM.ps1',
    where: 'Run this one command in Windows PowerShell, in your Cybertron folder:',
    network: 'Do not open Ollama to your network yourself: the guide takes care of the connection.',
    // The second name is what the guide uses when WSL cannot share the PC's 127.0.0.1.
    hosts: ['127.0.0.1', 'localhost', 'windows-host.cybertron.internal'],
  },
};

/** The provider that already uses the Ollama of the computer the grid runs on, or null. */
function localProvider(providers, hosts) {
  return providers.find((p) => {
    const parts = /^http:\/\/([^/:]+):11434\/v1\/*$/i.exec(String(p.base_url || '').trim());
    return Boolean(parts) && hosts.includes(parts[1].toLowerCase());
  }) || null;
}

/**
 * What the Local preset says for GET /api/host's platform: 'lima' (Mac) and 'wsl' (Windows) have a
 * guided setup: {title, text, where, command, after, manual}. null for every other grid: there the
 * preset's own note applies. `login`: the grid has the password login, so the command cannot add the
 * provider; it prints the values for the form instead.
 */
export function localGuide(platform, providers = [], login = false) {
  const guide = Object.prototype.hasOwnProperty.call(LOCAL_GUIDES, platform) ? LOCAL_GUIDES[platform] : null;
  if (!guide) return null;
  const existing = localProvider(providers, guide.hosts);
  return {
    title: existing ? `Ollama on ${guide.computer} is already set up` : `A model on ${guide.computer}`,
    text: existing
      ? `The provider "${existing.name}" uses it. Select it in the list to test it; you do not need to add it again.`
      : login
        ? 'One command sets it up. This grid has a password login, so you then add the provider here yourself.'
        : 'You do not need to fill in this form.',
    where: existing ? `To repair it or change the model: ${guide.where[0].toLowerCase()}${guide.where.slice(1)}` : guide.where,
    command: guide.command,
    after: login
      ? `It finds a model that fits ${guide.computer}, links it and prints the base URL, model and context size. Enter these in the form below and leave the API key empty. ${guide.network}`
      : `It finds a model that fits ${guide.computer}, links it and adds the provider by itself. ${guide.network}`,
    manual: 'For a model server on another machine (LM Studio, vLLM, Ollama), fill in the form below. That server must listen on the network. No API key needed.',
  };
}

export const isProtocol = (value) => PROTOCOLS.some(([id]) => id === value);

/** Protocol of a provider object; rows written before the field existed speak OpenAI. */
export const protocolOf = (provider) => (provider && isProtocol(provider.protocol) ? provider.protocol : 'openai');

/** The texts of the form that depend on the protocol. */
export function protocolTexts(protocol, { hasKey = false } = {}) {
  const claude = protocol === 'anthropic';
  const stored = '•••••••• stored — leave blank to keep';
  return {
    baseUrlHint: claude
      ? `Root of the Anthropic Messages API. Leave empty for ${ANTHROPIC_BASE_URL}.`
      : 'OpenAI-compatible root, normally ending in /v1.',
    baseUrlPlaceholder: claude ? ANTHROPIC_BASE_URL : 'https://api.deepseek.com/v1',
    keyPlaceholder: hasKey ? stored : claude ? 'sk-ant-… (from the Claude Console)' : 'sk-… (leave blank if the endpoint needs none)',
    modelPlaceholder: claude ? 'claude-opus-5-5' : 'deepseek-chat',
    temperatureHint: claude
      ? 'Not sent to Claude: API version 2026-10-21 refuses it. Only with an older anthropic-version header (Advanced) is it sent, limited to 0–1.'
      : '',
    extraPlaceholder: claude ? '{"thinking": {"type": "adaptive", "display": "summarized"}}' : '{"top_p": 0.9}',
    extraHint: claude
      ? 'For Claude options such as showing thinking text (the example above) or {"output_config": {"effort": "low"}}.'
      : 'For endpoint-specific options such as reasoning effort or top_p.',
  };
}

/**
 * Check a provider body before it is sent; throws an Error with a message for the user.
 * `draft` allows a missing model (LIST MODELS before one is chosen). For a provider that is not
 * added yet MODEL_UNSET is stored in its place (the server refuses an empty model). For a `saved`
 * provider the model is left out of the body instead, so the server keeps the one it has:
 * clearing the field to browse the list must not overwrite a working model. Returns the body.
 */
export function checkProvider(body, { draft = false, saved = false } = {}) {
  if (!body.name) throw new Error('Give the provider a name.');
  if (!isProtocol(body.protocol)) throw new Error('Choose the protocol the endpoint speaks.');
  const emptyOk = body.protocol === 'anthropic' && body.base_url === '';
  if (!emptyOk && !/^https?:\/\/[^\s/]+/i.test(body.base_url)) throw new Error('The base URL must start with http:// or https://.');
  if (!body.model || body.model === MODEL_UNSET) {
    if (!draft) throw new Error('Set the default model: the model name the endpoint serves. LIST MODELS shows what it offers.');
    if (saved) delete body.model;
    else body.model = MODEL_UNSET;
  }
  if (!Number.isInteger(body.context_tokens) || body.context_tokens < 1000) throw new Error('Context tokens must be a whole number of at least 1000.');
  if (!Number.isInteger(body.max_output_tokens) || body.max_output_tokens < 16) throw new Error('Max output tokens must be a whole number of at least 16.');
  if (body.temperature != null && !(body.temperature >= 0 && body.temperature <= 2)) throw new Error('Temperature must be between 0 and 2, or empty.');
  for (const [key, value] of Object.entries(body.headers || {})) {
    if (typeof value !== 'string') throw new Error(`Extra headers: the value of "${key}" must be a string.`);
  }
  return body;
}
