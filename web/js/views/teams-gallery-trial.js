// The test drive of a ready-made team: a made-up request goes through four steps, and nothing is created or sent.

import { api, errorText } from '../api.js';
import { h, button, busy, icon, replace } from '../dom.js';
import { field } from '../forms.js';
import { setMarkdown } from '../markdown.js';
import { scope } from '../store.js';
import { stepView, trialLine } from '../templates-model.js';
import { pageHead } from './teams-gallery-parts.js';
import { patchList, setText } from './teams-parts.js';

const version = (variant) => (variant === 'small' ? 'Small' : 'Large');
const SHAPES = { waiting: 'is-wait', running: 'is-run', done: 'is-done', failed: 'is-failed' };

function stepCard(index) {
  const title = h('h4');
  const label = h('p', { class: 'hint' });
  const model = h('span', { class: 'hint' });
  const word = h('span', { class: 'tpl-step-state' });
  const text = h('div', { class: 'tpl-step-text md' });
  const spin = h('div', { class: 'spinner small', 'aria-hidden': 'true' });
  const node = h('li', { class: 'tpl-step' },
    h('div', { class: 'tpl-step-head' }, h('span', { class: 'tpl-step-num', 'aria-hidden': 'true', text: String(index + 1) }),
      h('div', { class: 'tpl-head-text' }, title, label), spin, word),
    text, model);
  let drawn = null;
  return {
    node,
    patch({ step }) {
      for (const cls of Object.values(SHAPES)) node.classList.toggle(cls, cls === stepView(step.state).cls);
      setText(title, step.title || '');
      setText(label, step.label || '');
      setText(word, stepView(step.state).text);
      spin.hidden = step.state !== 'running';
      setText(model, [step.provider_name, step.model].filter(Boolean).join(', '));
      model.hidden = !model.textContent;
      if (drawn !== (step.text || '')) {
        drawn = step.text || '';
        setMarkdown(text, drawn);
      }
      text.hidden = !drawn;
    },
  };
}

/** choices() → {variant, resources, optional} of the set-up page, so that the same models are tried. */
export function trialPage(gallery, team, choices) {
  const subs = scope();
  let trial = null; // the last one the server knows, of whatever team
  let gone = false;
  const head = pageHead(team, { title: `Test drive: ${team.name}`, text: `See how the ${version(gallery.variant)} version works before you create it.`, back: () => gallery.openSetup(team) });
  const request = h('textarea', { rows: 6, maxLength: 4000, value: gallery.requests.get(team.id) ?? team.sample_request ?? '' });
  const restore = button('Back to the sample', { icon: 'reset', cls: 'ghost small', onClick: () => {
    request.value = team.sample_request || '';
    request.focus();
    renderRequest();
  } });
  const problem = h('p', { class: 'field-error', role: 'alert' });
  const line = h('p', { class: 'tpl-live', role: 'status' });
  const other = h('div', { class: 'callout callout-warn', hidden: true }, icon('info'), h('div', null, h('p')));
  const steps = h('ol', { class: 'tpl-steps', 'aria-label': 'Steps of the test drive' });
  const entries = new Map();
  const startBtn = button('Start test drive', { icon: 'play', cls: 'primary', onClick: () => start() });
  const stopBtn = button('Stop', { icon: 'stop', cls: 'warn', onClick: () => stop() });
  const setup = button('Set up this team', { icon: 'chevron', onClick: () => gallery.openSetup(team) });
  const node = h('div', { class: 'tpl-page' }, head.node,
    h('div', { class: 'callout' }, icon('shield'), h('div', null,
      h('p', { text: 'Nothing is created or sent. No program is made, no tools are used and nothing is saved.' }),
      h('p', { class: 'hint', text: 'Only the models you chose on the set-up page are asked, four times in all. A provider that charges for use charges for these answers.' }))),
    h('div', { class: 'tpl-request' }, field('Request', request, { hint: 'A made-up example. You can change it or write your own.' }), restore),
    problem, other, line, steps);

  const mine = () => (trial && trial.template === team.id ? trial : null);
  const running = () => Boolean(trial) && trial.state === 'running';

  function renderRequest() {
    gallery.requests.set(team.id, request.value); // for when the user comes back from the set-up page
    restore.hidden = request.value === (team.sample_request || '');
  }

  function render() {
    const own = mine();
    other.hidden = !running() || Boolean(own);
    if (!other.hidden) {
      const name = gallery.data.teams.find((t) => t.id === trial.template)?.name || 'another team';
      setText(other.querySelector('p'), `A test drive of ${name} is running. Stop it, or wait until it is finished, before you start this one.`);
    }
    setText(line, [trialLine(own), own && own.variant !== gallery.variant ? `This is the ${version(own.variant)} version.` : ''].filter(Boolean).join(' '));
    line.classList.toggle('is-good', own?.state === 'done');
    line.classList.toggle('is-bad', own?.state === 'failed');
    patchList(steps, entries, own ? (own.steps || []).map((step, index) => ({ step, index })) : [], (s) => `${own.id}-${s.index}`, (s) => stepCard(s.index));
    steps.hidden = !own;
    const hadFocus = document.activeElement === startBtn || document.activeElement === stopBtn;
    startBtn.hidden = running();
    stopBtn.hidden = !running();
    setText(startBtn.querySelector('.btn-label'), own ? 'Start again' : 'Start test drive');
    request.readOnly = Boolean(own) && running();
    // A hidden button keeps the focus until the page is drawn again, so nobody can wait for it to be lost.
    const shown = running() ? stopBtn : startBtn;
    if (hadFocus && document.activeElement !== shown) shown.focus();
  }

  function take(now) {
    if (gone) return;
    // An answer can arrive after the event that says how it ended.
    if (now && trial && now.id === trial.id && now.state === 'running' && trial.state !== 'running') return;
    trial = now || null;
    render();
  }

  /** The button that was pressed is hidden by now when the event came before the answer: the other one gets the focus. */
  function keepFocus(had) {
    const now = document.activeElement;
    if (had && !gone && (!now || now === document.body || now.hidden)) (running() ? stopBtn : startBtn).focus();
  }

  async function start() {
    problem.textContent = '';
    if (!request.value.trim()) {
      problem.textContent = 'Write a request first.';
      request.focus();
      return;
    }
    const had = document.activeElement === startBtn;
    try {
      const data = await busy(startBtn, () => api.post(`/api/templates/${encodeURIComponent(team.id)}/trial`, { ...choices(), request: request.value.trim() }));
      // An event may have brought something newer than this answer already.
      if (data && !(trial && trial.id === data.trial.id)) take(data.trial);
    } catch (err) {
      if (!gone) problem.textContent = errorText(err);
    }
    keepFocus(had);
  }

  async function stop() {
    problem.textContent = '';
    const had = document.activeElement === stopBtn;
    try {
      const data = await busy(stopBtn, () => api.post('/api/templates/trial/stop'));
      if (data && data.trial) take(data.trial);
      else await load();
    } catch (err) {
      if (!gone) problem.textContent = errorText(err);
    }
    keepFocus(had);
  }

  async function load() {
    try {
      take((await api.get('/api/templates/trial')).trial);
    } catch (err) {
      console.warn('test drive not loaded', err);
    }
  }

  request.addEventListener('input', () => {
    problem.textContent = '';
    renderRequest();
  });
  subs.on('template.trial', take);
  subs.on('resync', load);
  renderRequest();
  render();
  load();

  return {
    node,
    title: 'Add a team',
    actions: [setup, stopBtn, startBtn],
    focus: () => head.heading.focus(),
    destroy() {
      gone = true;
      subs.dispose();
    },
  };
}
