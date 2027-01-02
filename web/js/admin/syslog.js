// The card "Send events to a log collector" on the Flight recorder page (SPEC section 13.2).

import { api } from '../api.js';
import { h, button, replace, bytes, ago, readFileText } from '../dom.js';
import { act, confirmDialog, toastError } from '../modal.js';
import { field, nextId } from '../forms.js';
import { scope } from '../store.js';
import { loaded, resultLine, toggle } from './common.js';

const KINDS = [
  ['security', 'Security', 'Approvals, rules, the kill switch, sign-ins, paired devices.'],
  ['admin', 'Changes of settings', 'What was changed in the app, and by whom.'],
  ['runs', 'Runs', 'Model calls, tool uses, file changes and their cost.'],
];

/** What the card says about the queue and the connection. */
export function statusText(on, status) {
  const waiting = status.waiting ? `${status.waiting.toLocaleString('en-US')} ${status.waiting === 1 ? 'event waits' : 'events wait'} (${bytes(status.waiting_bytes)}).` : '';
  if (!on) return waiting ? `Off. ${waiting}` : 'Off.';
  if (status.error) return `${status.error} ${waiting} Cybertron keeps trying.`.replace('  ', ' ');
  if (status.last_sent) return `Working. Last sent ${ago(status.last_sent)}.`;
  return waiting ? `Connecting. ${waiting}` : 'On. Nothing was sent yet.';
}

function pem(label, hint, value, has) {
  const area = h('textarea', { rows: 3, class: 'mono', spellcheck: false, autocomplete: 'off', value, placeholder: has ? 'Stored. Paste another one to replace it.' : '-----BEGIN …' });
  const file = h('input', { type: 'file', class: 'sr-only', accept: '.pem,.crt,.cer,.key,text/plain', 'aria-label': `${label}: choose a file`, tabIndex: -1 });
  file.addEventListener('change', async () => {
    try {
      if (file.files[0]) area.value = await readFileText(file.files[0]);
    } catch (err) {
      toastError(err);
    }
    file.value = '';
  });
  return { area, node: h('div', { class: 'sys-pem' }, field(label, area, { hint }), file, button('Choose a file', { icon: 'upload', cls: 'small', onClick: () => file.click() })) };
}

export function syslogCard() {
  const live = scope();
  const slot = h('div', { class: 'stack' });
  let alive = true;

  function draw(cfg) {
    let on = cfg.on;
    const status = h('p', { class: 'hint', role: 'status' });
    const showStatus = (s) => {
      status.textContent = statusText(on, s);
      status.classList.toggle('sys-bad', Boolean(on && s.error));
    };
    showStatus(cfg.status);
    live.dispose();
    live.on('admin.syslog', showStatus);

    const host = h('input', { type: 'text', value: cfg.host, placeholder: 'logs.example.net', spellcheck: false, autocomplete: 'off', maxLength: 253 });
    const port = h('input', { type: 'number', min: 1, max: 65535, value: String(cfg.port) });
    const size = h('input', { type: 'number', min: cfg.limits.max_mb[0], max: cfg.limits.max_mb[1], value: String(cfg.max_mb) });
    const boxes = KINDS.map(([id, title, hint]) => {
      const input = h('input', { type: 'checkbox', id: nextId('sys-kind'), checked: cfg.categories.includes(id) });
      return { id, input, node: h('label', { class: 'sys-kind', for: input.id }, input, h('span', null, h('span', { text: title }), h('span', { class: 'hint', text: hint }))) };
    });
    const ca = pem('Certificate of the collector\'s authority', 'Only needed when your own authority issued the collector\'s certificate.', cfg.ca, false);
    const cert = pem('Client certificate', 'Only needed when the collector asks who is sending (two-way certificates). Then nobody else on the network can send it false events.', cfg.cert, false);
    const key = pem('Private key of the client certificate', 'Stored on this grid and never shown again. Without a password.', '', cfg.has_key);

    const values = () => ({
      host: host.value.trim(), port: Number(port.value), max_mb: Number(size.value), categories: boxes.filter((b) => b.input.checked).map((b) => b.id),
      ca: ca.area.value, cert: cert.area.value, ...(key.area.value.trim() ? { key: key.area.value } : {}),
    });
    const store = async (body) => {
      const next = await api.put('/api/admin/syslog', body);
      on = next.on;
      showStatus(next.status);
      return next;
    };
    const main = toggle({
      title: 'Send events to a log collector',
      hint: 'For Splunk, Elastic and others: the modern syslog format over an encrypted connection.',
      info: [
        'Cybertron sends what the flight recorder notes to a server that you choose, line by line, over TLS. Data leaves this machine.',
        'Commands, file names, chats and other contents are left out unless you switch them on below. Names of programs and of tools are included. Known secrets are never sent.',
        'While the collector is away, events wait on this grid and are sent later. After a broken connection a few can arrive twice.',
        'To undo it, switch it off. What was sent stays with the collector.',
      ],
      value: cfg.on,
      confirm: () => ({ title: 'Send events to a log collector?', message: `Events about your programs will leave this machine and go to ${host.value.trim() || 'the collector'}.`, detail: 'You can switch it off at any time.' }),
      save: (wanted) => store(wanted ? { ...values(), on: true } : { on: false }),
    });
    const verify = toggle({
      title: 'Check the collector\'s certificate',
      hint: 'Keep this on. It makes sure that the events go to your collector and to nobody else.',
      info: [
        'Cybertron only sends when the certificate of the collector is valid and belongs to its name.',
        'Without the check, somebody on the network could pretend to be the collector and read everything. To undo it, switch it on again.',
      ],
      value: cfg.verify,
      save: async (wanted) => {
        if (!wanted && !(await confirmDialog({ title: 'Send without checking?', message: 'Somebody on your network could pretend to be the collector and read the events.', confirmLabel: 'Do not check', danger: true }))) throw new Error('The certificate is still checked.');
        await store({ verify: wanted });
      },
    });
    const contents = toggle({
      title: 'Include contents',
      hint: 'Commands, file names, questions, and what programs and models wrote.',
      warn: true,
      info: [
        'Adds what was said and done to each event. This can be private. Secrets that Cybertron knows are still replaced.',
        'To undo it, switch it off. What was sent already stays with the collector.',
      ],
      value: cfg.contents,
      confirm: { title: 'Send contents too?', message: 'Commands, file names and texts from your chats will go to the log collector.' },
      save: (wanted) => store({ contents: wanted }),
    });
    const result = h('div');
    const test = button('Test', { icon: 'bolt', cls: 'warn', onClick: () => act(test, async () => {
      replace(result);
      const answer = await api.post('/api/admin/syslog/test', values());
      replace(result, resultLine(answer.ok ? 'ok' : 'error', answer.ok ? 'The test event was sent' : 'The test event was not sent', answer.text));
    }) });
    const save = button('Save', { cls: 'primary', onClick: () => act(save, async () => {
      const next = await store(values());
      key.area.value = '';
      key.area.placeholder = next.has_key ? 'Stored. Paste another one to replace it.' : '-----BEGIN …';
    }, { success: 'Saved.' }) });
    const clear = button('Delete waiting events', { cls: 'ghost small', onClick: async () => {
      if (!(await confirmDialog({ title: 'Delete the waiting events?', message: 'They will never reach the collector. The flight recorder keeps its own copy.', confirmLabel: 'Delete', danger: true }))) return;
      await act(clear, async () => {
        await api.post('/api/admin/syslog/clear');
        showStatus((await api.get('/api/admin/syslog')).status);
      });
    } });
    return [main.node, status,
      h('div', { class: 'sys-where' }, field('Collector (name or address)', host), field('Port', port, { hint: 'Usually 6514' })),
      h('fieldset', { class: 'sys-kinds' }, h('legend', { class: 'label', text: 'Which events' }), boxes.map((b) => b.node)),
      contents.node, verify.node,
      h('details', { class: 'advanced' }, h('summary', { text: 'Certificates and queue' }), h('div', { class: 'stack sys-more' }, ca.node, cert.node, key.node,
        field('Keep at most (MB) while the collector is away', size, { hint: 'When it is full, the oldest events are dropped, and the collector is told how many.' }), clear)),
      result, h('div', { class: 'form-actions' }, test, save)];
  }
  loaded(slot, () => api.get('/api/admin/syslog'), draw, () => alive);
  return {
    node: h('section', { class: 'card stack' }, h('h2', { text: 'Log collector' }), slot),
    destroy() {
      alive = false;
      live.dispose();
    },
  };
}
