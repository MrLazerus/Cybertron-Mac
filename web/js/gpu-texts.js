// "Use GPU" (SPEC section 14): turns the answers of /api/gpu and the facts on approval cards into plain sentences.
// No DOM here, so tests can run it under Node. Everything that comes from a program or a host stays plain text.

const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const round = (n, digits = 1) => String(Math.round(Number(n) * 10 ** digits) / 10 ** digits);
const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

/** 'this Mac' or 'this computer' */
export const place = (doc) => (doc && doc.platform === 'mac' ? 'this Mac' : 'this computer');

/** 620 → '620 MB', 3174 → '3.1 GB' */
export function size(mb) {
  const n = Number(mb) || 0;
  return n >= 1000 ? `${round(n / 1024)} GB` : `${Math.ceil(n)} MB`;
}

/** 40 → '40 minutes', 150 → '2.5 hours' */
export function duration(minutes) {
  const n = Math.max(1, Math.ceil(Number(minutes) || 0));
  return n < 90 ? plural(n, 'minute') : plural(Number(round(n / 60)), 'hour');
}

// --- states ---------------------------------------------------------------------------------

/** Use GPU is on, whatever it is doing right now. */
export const isOn = (doc) => ['on', 'running', 'paused'].includes(doc.state);

const ENDED_PHASES = ['done', 'failed', 'stopped'];
/** Something is being downloaded, tested or removed. */
export const isBusy = (doc) => doc.state === 'setting_up' || Boolean(doc.progress && !ENDED_PHASES.includes(doc.progress.phase));

const STATES = {
  off: { title: 'Use GPU is off', kind: 'info', text: '' },
  setting_up: { title: 'Setting up', kind: 'info', text: '' },
  on: { title: 'Ready', kind: 'ok', text: 'No training job is running.' },
  running: { title: 'A training job is running', kind: 'ok', text: '' },
  paused: { title: 'GPU jobs are paused', kind: 'warn', text: 'Switch "Pause GPU jobs" off to go on.' },
  halted: { title: 'Stopped for safety', kind: 'error', text: 'Every job was ended. Nothing runs on the GPU until you allow it again.' },
  unavailable: { title: 'Not available on this device', kind: 'info', text: '' },
};

// What was asked for, while it is not the setup itself. Use GPU can be off meanwhile.
const TASKS = {
  test: 'Testing', 'model-add': 'Downloading a model', 'model-remove': 'Removing a model', 'converter-add': 'Adding the converter',
  'remove-install': 'Removing the training tools', 'clear-halt': 'Allowing Use GPU again', 'host-update': 'Putting the newer GPU part in place',
};
/** What the progress belongs to: 'on' is the setup, '' is not known. */
export const requestOf = (doc) => doc.progress?.request || '';

/** '1.9.2' is older than '1.10.0'. False when one of them is not a version. */
function older(version, than) {
  const [a, b] = [version, than].map((text) => (/^\d+(\.\d+)*$/.test(text || '') ? text.split('.').map(Number) : null));
  if (!a || !b) return false;
  for (let n = 0; n < Math.max(a.length, b.length); n += 1) {
    if ((a[n] || 0) !== (b[n] || 0)) return (a[n] || 0) < (b[n] || 0);
  }
  return false;
}

/** On Windows an upgrade from Settings does not reach the part outside. version: of the Cybertron that answers. */
function installerText(doc, version) {
  if (doc.platform !== 'windows') return '';
  if (doc.offer && older(doc.offer.host_version, version)) {
    return 'The Windows part of Cybertron is older than the rest. An upgrade in Settings does not replace it: run the Windows installer of the new version once.';
  }
  return !doc.offer && doc.state === 'unavailable'
    ? 'If that does not help, run the Windows installer of this version once. An upgrade in Settings does not replace the Windows part.' : '';
}

/** {title, kind: 'ok' | 'info' | 'warn' | 'error', texts: [...]} */
export function stateOf(doc, version = '') {
  let known = STATES[doc.state] || STATES.unavailable;
  if (doc.state === 'setting_up' && requestOf(doc) !== 'on') known = { ...known, title: TASKS[requestOf(doc)] || 'This takes a moment' };
  const texts = [doc.reason, known.text].filter((text, n, all) => text && all.indexOf(text) === n);
  if (doc.comes_back && doc.state === 'off') texts.push('It was on before, and comes back on by itself when the test passes.');
  if (doc.host_update) texts.push(`A newer GPU part for ${place(doc)} came with the last upgrade. It is put in place by itself.`);
  texts.push(...[installerText(doc, version)].filter(Boolean));
  const silent = doc.state === 'unavailable' && doc.connected; // it is on, but nobody answers
  return { title: silent ? 'Use GPU does not answer' : known.title, kind: silent ? 'warn' : known.kind, texts };
}

/** Why this card cannot train, when it is one that Cybertron knows: the same sentences as in the Windows helper. */
function cardText(doc) {
  const offer = doc.offer;
  if (!offer || doc.platform !== 'windows') return '';
  if (offer.backend === 'windows-rocm') return 'Preview: Cybertron sees this AMD card, but it cannot train on it yet.';
  if (offer.situation !== 'wrong-gpu') return '';
  return /intel.*\barc\b/i.test(doc.device.name) ? 'Experimental: Cybertron sees this Intel card, but it cannot train on it yet.' : "Can't train on this GPU.";
}

/** What this computer has and what it can do with it; '' when that is not known. */
export function deviceText(doc) {
  const device = doc.device;
  if (!device || !device.name) return '';
  const article = /^([aeiou]|nvidia)/i.test(device.name) ? 'an' : 'a';
  const memory = device.memory_gb ? ` with ${device.memory_gb} GB of memory` : '';
  let can = '';
  if (doc.state === 'unavailable') can = cardText(doc); // never that it can: the state says it cannot
  else if (doc.largest_billions > 0) can = `It can fine-tune models up to about ${doc.largest_billions} billion parameters.`;
  else if (memory) can = 'That is too little to train models.';
  return [`${capital(place(doc))} has ${article} ${device.name}${memory}.`, can].filter(Boolean).join(' ');
}

/** Short facts for the status area: [[label, value], ...] */
export function facts(doc) {
  const limits = doc.limits || {};
  const usage = doc.usage || {};
  const out = [];
  if (limits.memory_gb) out.push(['One job may use', `${limits.memory_gb} GB of memory`]);
  if (limits.train_hours) out.push(['One job may take', `at most ${plural(limits.train_hours, 'hour')}`]);
  if (doc.free_gb != null) out.push(['Free space', `${doc.free_gb} GB`]);
  if (doc.memory_in_use_gb) out.push(['Memory in use now', `${doc.memory_in_use_gb} GB`]);
  if (usage.jobs_today) out.push(['Today', `${plural(usage.jobs_today, 'job')}, ${duration((usage.gpu_seconds_today || 0) / 60)}`]);
  return out;
}

// --- switching on ------------------------------------------------------------------------------

/** Everything the one question before switching on shows. auth: 'none' | 'password' */
export function onQuestion(doc, auth) {
  const here = place(doc);
  const offer = doc.offer || {};
  const items = offer.installed ? [] : offer.install || [];
  const total = items.reduce((sum, item) => sum + (Number(item.size_mb) || 0), 0);
  const sudo = doc.sudo_programs || [];
  const names = sudo.join(', ');
  return {
    title: 'Turn on Use GPU?',
    text: `Programs you allow can then ask to train AI models on the graphics chip (GPU) of ${here}. Every training job still asks you first.`,
    device: deviceText(doc),
    items: items.map((item) => [[item.title, item.version].filter(Boolean).join(' '), size(item.size_mb)]),
    installs: items.length ? `Cybertron installs this on ${here}, only inside its own folder:` : 'Nothing needs to be installed.',
    total: items.length ? `Together ${size(total)}.${doc.free_gb == null ? '' : ` ${capital(here)} has ${doc.free_gb} GB of free space.`}` : '',
    tight: items.length && doc.free_gb != null && total > doc.free_gb * 1024 ? 'That is more than the free space. Free some space first.' : '',
    after: `Then a short test runs on ${here}. You can cancel at any time, and switch Use GPU off again with one click.`,
    privacy: `What programs train with and the models they make stay on ${here}. A training job cannot use the internet, and cannot read your own files.`,
    sudo: sudo.length ? `${names} ${sudo.length === 1 ? 'has' : 'have'} Sudo, which is full control of the machine the programs run on. Take Sudo away first, under Resources, and restart the desktop of ${sudo.length === 1 ? 'that program' : 'those programs'}. Then turn on Use GPU.` : '',
    login: auth === 'none' ? 'Cybertron has no login here, so everybody who can open this page can turn this on, and can answer the questions that training jobs ask.' : '',
    preview: doc.preview ? PREVIEW : '',
    confirm: items.length ? 'Install and turn on' : 'Turn on',
  };
}

export const PREVIEW = 'Preview: this has not been tried on real hardware of this kind yet, so it may not work.';

// --- the setup ------------------------------------------------------------------------------------

const STEPS = [
  ['downloading', 'Download the training tools'],
  ['checking', 'Check what was downloaded'],
  ['installing', 'Install it'],
  ['testing', 'Test it'],
  ['starting', 'Turn on'],
];
const ALONE = {
  waiting: 'Starting', downloading: 'Downloading', checking: 'Checking what was downloaded', installing: 'Installing', testing: 'Testing',
  starting: 'Starting', removing: 'Removing', updating: 'Putting the newer GPU part in place',
};

/** One line for each step: {label, state: 'done' | 'now' | 'next'}. Empty when this is not the setup: then there is one thing to say. */
export function setupSteps(doc) {
  const progress = doc.progress;
  if (doc.state !== 'setting_up' || requestOf(doc) !== 'on') return [];
  const at = STEPS.findIndex(([phase]) => phase === progress.phase);
  const rows = STEPS.map(([, label], n) => ({ label, state: n < at ? 'done' : n === at ? 'now' : 'next' }));
  if (at < 0) rows.unshift({ label: `Wait for ${place(doc)}`, state: 'now' });
  return rows;
}

/** What is being done, without numbers, so that it can be read aloud once: 'Downloading' */
export const phaseText = (doc) => (isBusy(doc) ? ALONE[doc.progress?.phase] || ALONE.waiting : '');

/** {value, max, text} for the bar, or null when there is nothing to count. */
export function amount(progress) {
  if (!progress || ENDED_PHASES.includes(progress.phase) || !(progress.total > 0)) return null;
  const done = Math.min(progress.done || 0, progress.total);
  let text = `${Math.round((done / progress.total) * 100)} %`;
  if (progress.phase === 'downloading') text = `${size(done)} of ${size(progress.total)}`;
  if (progress.phase === 'testing') text = `${done} of ${progress.total} checks done`;
  return { value: done, max: progress.total, text };
}

/** For somebody who has just cancelled it: {kind, title, text, detail}. */
export const cancelled = (request) => (request === 'on'
  ? { kind: 'info', title: 'The setup was cancelled', text: 'What was downloaded is kept.', detail: '' }
  : { kind: 'info', title: TASKS[request] ? 'Cancelled' : 'Use GPU was turned off', text: '', detail: '' });

/** How the last step ended, when that needs saying: {kind, title, text, detail}, or null. */
export function outcome(doc) {
  const progress = doc.progress;
  if (!progress || isBusy(doc)) return null;
  const request = requestOf(doc);
  if (progress.phase === 'failed') {
    return {
      kind: 'error', title: isOn(doc) || TASKS[request] ? 'That did not work' : 'Use GPU could not be turned on',
      text: progress.message || 'Something went wrong.', detail: progress.detail || '',
    };
  }
  if (progress.phase !== 'stopped') return null;
  if (progress.failure) { // it was on, and something ended it; a halt and a lock are in the state already
    return doc.state === 'off' && !doc.locked && progress.failure !== 'halted'
      ? { kind: 'warn', title: 'Use GPU was turned off', text: progress.message || '', detail: progress.detail || '' } : null;
  }
  return request === 'on' || TASKS[request] ? cancelled(request) : null; // an ordinary Off ends with "stopped" too
}

/** The newest test: {passed, at, message}, or null. While Use GPU is off only last_test knows. */
export function lastTest(doc) {
  const { checked, last_test: last } = doc;
  if (last && (!checked || String(last.at || '') > String(checked.at || ''))) return { passed: Boolean(last.ok), at: last.at, message: last.message || '' };
  return checked ? { passed: checked.passed, at: checked.at, message: '' } : null;
}

/** The last test: {kind, title, text}. when: the time as it is shown. */
export function testResult(doc, when) {
  const on = capital(place(doc));
  const test = lastTest(doc);
  if (!test) return { kind: 'info', title: 'Not tested yet', text: 'The test runs by itself when you turn on Use GPU.' };
  const at = when ? ` Last test: ${when}.` : '';
  return test.passed
    ? { kind: 'ok', title: `${on} can train models`, text: `A training job had no internet, stayed in its own folder, and was stopped when it took too much. A short practice run worked.${at}` }
    : { kind: 'error', title: 'The test did not pass', text: `${test.message ? `${test.message} ` : ''}No training runs on ${place(doc)} until it passes. Run the test again.${at}` };
}

// --- jobs ------------------------------------------------------------------------------------------

const JOB_TITLES = {
  gpu_lora_train: (j) => `Train ${j.model || 'a model'}${j.name ? `, result ${j.name}` : ''}`,
  gpu_evaluate: (j) => `Measure ${j.model || 'a model'}`,
  gpu_fuse: (j) => `Merge what was learned into ${j.name || 'a model'}`,
  gpu_quantize: (j) => `Make a smaller copy of ${j.model || 'a model'}`,
  gpu_convert_gguf: (j) => `Turn ${j.model || 'a model'} into one file for Ollama`,
  gpu_ollama_add: (j) => `Add ${j.model || 'a model'} to Ollama${j.name ? ` as ${j.name}` : ''}`,
};
export const jobTitle = (job) => (JOB_TITLES[job.tool] ? JOB_TITLES[job.tool](job) : `GPU job ${job.name || job.id}`);

const JOB_STATES = { queued: 'Waiting', running: 'Running', paused: 'Paused', done: 'Done', failed: 'Failed', cancelled: 'Cancelled' };
export const jobState = (job) => JOB_STATES[job.state] || 'Unknown';
export const jobEnded = (job) => ['done', 'failed', 'cancelled'].includes(job.state);

/** 'Step 120 of 600, about 25 minutes left.' */
export function jobLine(job) {
  const parts = [];
  if (job.state === 'queued') parts.push(job.place > 1 ? `Number ${job.place} in the queue` : 'Next in the queue');
  else if (!jobEnded(job) && job.steps > 0) parts.push(`Step ${job.step || 0} of ${job.steps}`);
  if (job.state === 'running' && job.minutes_left != null) parts.push(`about ${duration(job.minutes_left)} left`);
  const sentences = parts.length ? [`${parts.join(', ')}.`] : [];
  if (job.state === 'paused' && job.paused_reason) sentences.push(job.paused_reason);
  if (job.resumed_from && !jobEnded(job)) sentences.push('It went on after a pause.');
  if (job.error) sentences.push(job.error);
  return sentences.join(' ');
}

/** Running first, then paused, the queue, and the newest of the finished ones. */
export function sortJobs(jobs, finished = 10) {
  const order = ['running', 'paused', 'queued'];
  const open = jobs.filter((j) => !jobEnded(j))
    .sort((a, b) => order.indexOf(a.state) - order.indexOf(b.state) || (a.place || 0) - (b.place || 0));
  const ended = jobs.filter(jobEnded).sort((a, b) => String(b.finished_at || '').localeCompare(String(a.finished_at || '')));
  return [...open, ...ended.slice(0, finished)];
}

const METRICS = {
  train_loss: 'Training loss', val_loss: 'Test loss', test_loss: 'Test loss', loss: 'Loss', perplexity: 'Perplexity',
  tokens_per_second: 'Tokens per second', memory_gb: 'Most memory used (GB)', peak_memory_gb: 'Most memory used (GB)',
};
/** [[label, value], ...] of the numbers a job has reported. */
export function metricRows(metrics) {
  return Object.entries(metrics || {})
    .filter(([, value]) => typeof value === 'number' || typeof value === 'string')
    .map(([key, value]) => [METRICS[key] || capital(key.replaceAll('_', ' ')), typeof value === 'number' ? round(value, 3) : value]);
}

// --- models ------------------------------------------------------------------------------------------

export function modelLine(model) {
  return [`${round(model.billions)} billion parameters`, size(model.size_mb), model.license ? `license: ${model.license}` : ''].filter(Boolean).join(' · ');
}

export function addModelQuestion(model, doc) {
  return {
    title: `Download ${model.title}?`,
    message: `${model.title} is downloaded to ${place(doc)}: ${size(model.size_mb)}. Programs you allow can then ask to train it.`,
    detail: `${model.license ? `License: ${model.license}. By downloading it you accept its terms. ` : ''}${doc.free_gb == null ? '' : `Free space: ${doc.free_gb} GB.`}`.trim() || null,
    confirmLabel: 'Download',
    careful: true,
  };
}

export function removeModelQuestion(model, doc) {
  return {
    title: `Remove ${model.title}?`,
    message: `The model is deleted from ${place(doc)}. What programs trained with it stays, but needs the model again to be used.`,
    confirmLabel: 'Remove',
    danger: true,
  };
}

export function removeInstallQuestion(doc) {
  return {
    title: 'Remove the training tools?',
    message: `The tools Cybertron installed for training are deleted from ${place(doc)}. Models, results and the log stay.`,
    detail: 'They are downloaded again when you turn on Use GPU the next time.',
    confirmLabel: 'Remove',
    danger: true,
  };
}

export function clearHaltQuestion(doc) {
  return {
    title: 'Allow Use GPU again?',
    message: `Use GPU was stopped for safety on ${place(doc)}. Allow it again only if you know why it was stopped.`,
    detail: 'Jobs that were ended do not start again. This is written to the log. Use GPU itself stays off until you turn it on.',
    confirmLabel: 'Allow again',
    careful: true,
  };
}

export function converterQuestion(doc) {
  const items = doc.offer?.converter || [];
  const total = items.reduce((sum, item) => sum + (Number(item.size_mb) || 0), 0);
  return {
    title: 'Add the converter?',
    message: `It turns a trained model into one file that Ollama and other programs can run. Cybertron installs it on ${place(doc)}, only inside its own folder: ${
      items.map((item) => `${[item.title, item.version].filter(Boolean).join(' ')} (${size(item.size_mb)})`).join(', ')}. Together ${size(total)}.`,
    detail: doc.free_gb == null ? null : `Free space: ${doc.free_gb} GB.`,
    confirmLabel: 'Install',
    careful: true,
  };
}

const RESULTS = { adapter: 'What a model learned (adapter)', model: 'Finished model', gguf: 'Finished model, one file (GGUF)', report: 'Report' };
export const resultKind = (result) => RESULTS[result.kind] || 'Result';
export const forOllama = (result) => ['model', 'gguf'].includes(result.kind);
export const resultSize = (result) => size((result.files || []).reduce((sum, file) => sum + (Number(file.bytes) || 0), 0) / 1024 ** 2);

/** Why this cannot be a name in Ollama; '' when it can. */
export function ollamaNameProblem(name) {
  if (!name) return 'Enter a name.';
  return /^[a-z0-9][a-z0-9._-]{0,63}$/.test(name) ? '' : 'Use small letters, digits, dots and dashes, at most 64, and start with a letter or a digit.';
}

// --- the guide and the units ------------------------------------------------------------------------------

export const GUIDE_HEAD = ['Model size', 'Examples at once', 'Longest example', 'Memory', '100 steps take'];
export function guideRows(guide) {
  return ((guide && guide.sizing) || []).map((row) => [
    `${row.billions} billion`, String(row.batch_size), `${row.max_seq_length} tokens`, `about ${row.memory_gb} GB`, `about ${duration(row.minutes_per_100_steps)}`,
  ]);
}
export const GUIDE_TEXT = 'Settings that fit on this computer. Programs see the same table when they plan a job. Start small: 100 to 200 steps with at least 50 examples show whether the data is good. All numbers are estimates.';

export function unitLine(unit) {
  const used = `${round(unit.used_hours || 0)} hours used in the last 7 days`;
  return unit.queued_hours ? `${used}, ${round(unit.queued_hours)} more waiting or running` : used;
}

/** The number in the field: {hours: number | null} or {problem}. Empty or 0 means no GPU hours. */
export function readHours(text) {
  const trimmed = String(text ?? '').trim().replace(',', '.');
  if (!trimmed) return { hours: null };
  const hours = Number(trimmed);
  if (!Number.isFinite(hours) || hours < 0 || hours > 168) return { problem: 'Enter a number of hours from 0 to 168, or leave it empty.' };
  return { hours: hours || null };
}

// --- tools and approval cards --------------------------------------------------------------------------------

export const isGpuTool = (name) => String(name || '').startsWith('gpu_');

const TOOL_LABELS = {
  gpu_capabilities: 'look at the GPU', gpu_workspace_list: 'list models and results', gpu_dataset_upload: 'copy training data',
  gpu_lora_train: 'train', gpu_evaluate: 'measure', gpu_fuse: 'merge', gpu_quantize: 'make smaller', gpu_convert_gguf: 'convert',
  gpu_ollama_add: 'add to Ollama', gpu_job_status: 'look at a job', gpu_job_cancel: 'cancel a job', gpu_artifact_fetch: 'fetch a result',
};
export const gpuToolLabel = (name) => `GPU · ${TOOL_LABELS[name] || String(name).replace(/^gpu_/, '').replaceAll('_', ' ')}`;

/**
 * What an approval card says: {title, facts: [[label, value]], warnings, details}. gpu: what the server put on the
 * card, or nothing, and then the arguments have to do.
 */
export function approvalView(gpu, args, programName = 'The program') {
  const g = gpu && typeof gpu === 'object' ? gpu : {};
  const list = (value) => (Array.isArray(value) ? value : []);
  const known = list(g.facts).filter((row) => Array.isArray(row) && row.length === 2).map(([label, value]) => [String(label), String(value)]);
  const estimates = [
    Number(g.minutes) > 0 ? ['Time', `about ${duration(g.minutes)}`] : null,
    Number(g.memory_gb) > 0 ? ['Memory', `about ${g.memory_gb} GB`] : null,
  ].filter(Boolean);
  return {
    title: g.title ? String(g.title) : `${programName} wants to use the GPU of this computer.`,
    facts: [...known, ...estimates],
    warnings: list(g.warnings).map(String),
    details: { ...(g.details && typeof g.details === 'object' ? g.details : {}), arguments: args ?? {} },
  };
}
