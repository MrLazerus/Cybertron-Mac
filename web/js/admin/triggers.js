// Settings > Triggers (SPEC section 13.6): work that starts when something happens.

import { api } from '../api.js';
import { h, ago, button, debounce, fullTime, icon, replace } from '../dom.js';
import { act, confirmDialog, openModal, toast } from '../modal.js';
import { field } from '../forms.js';
import { getProgram, programList, scope } from '../store.js';
import { empty, keepPlace, loaded, page, resultLine, toggle } from './common.js';
import { linkCard } from './devices.js';

const KINDS = { schedule: 'At a time', folder: 'A new file in a folder', email: 'A new email', push: 'New code in a repository', form: 'A web form' };
const STATUS = { waiting: ['Waiting', 'badge-pin'], submitted: ['Next in line', 'badge-memory'], running: ['Running', 'badge-memory'], done: ['Done', 'badge-user'], failed: ['Failed', 'badge-off'], skipped: ['Skipped', 'badge-off'], interrupted: ['Interrupted', 'badge-off'] };
const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const HOW = [['every 30m', 'Every 30 minutes'], ['every 1h', 'Every hour'], ['every 4h', 'Every 4 hours'], ['daily', 'Every day'], ['weekdays', 'Monday to Friday'], ['weekly', 'Once a week'], ['own', 'Something else']];

/** The choices of the form → the text that the server keeps. */
export function scheduleText({ how, time = '09:00', day = '1', own = '' }) {
  if (how === 'own') return own.trim();
  if (how.startsWith('every ')) return how;
  const [hour, minute] = time.split(':').map(Number);
  return `${minute || 0} ${hour || 0} * * ${{ daily: '*', weekdays: '1-5', weekly: day }[how]}`;
}

/** The other way round. What the choices cannot show stays as it is written. */
export function scheduleChoice(text) {
  if (['every 30m', 'every 1h', 'every 4h'].includes(text)) return { how: text };
  const found = /^(\d{1,2}) (\d{1,2}) \* \* (\*|1-5|[0-6])$/.exec(text);
  if (!found) return { how: 'own', own: text };
  const time = `${found[2].padStart(2, '0')}:${found[1].padStart(2, '0')}`;
  return found[3] === '*' ? { how: 'daily', time } : found[3] === '1-5' ? { how: 'weekdays', time } : { how: 'weekly', time, day: found[3] };
}

/** One line that says when a trigger starts. */
export function describe(trigger) {
  const c = trigger.config;
  if (trigger.kind === 'schedule') {
    const { how, time, day } = scheduleChoice(c.schedule);
    if (how === 'own') return `On the schedule ${c.schedule}`;
    if (how === 'weekly') return `Every ${DAYS[Number(day)]} at ${time}`;
    const words = HOW.find(([value]) => value === how)[1];
    return time ? `${words} at ${time}` : words;
  }
  if (trigger.kind === 'folder') return `When a new file is in ${c.path}`;
  if (trigger.kind === 'email') return `When an email arrives for ${c.user}${c.sender ? `, from ${c.sender}` : ''}${c.subject ? `, with "${c.subject}" in the subject` : ''}`;
  if (trigger.kind === 'push') return `When there is new code in ${c.url} (${c.branch})`;
  return 'When somebody sends the web form';
}

const input = (value, more = {}) => h('input', { type: 'text', autocomplete: 'off', spellcheck: false, value: value ?? '', ...more });
const secretInput = (old) => input('', { type: 'password', autocomplete: 'new-password', maxLength: 1000, placeholder: old?.has_secret ? 'Saved. Write here to replace it.' : '' });
const choice = (items, value, more = {}) => {
  const select = h('select', more, items.map(([key, text]) => h('option', { value: key, text })));
  if (value != null) select.value = String(value);
  return select;
};

/** The fields of one kind. Returns {node, config(), secret()}. */
function sourceFields(kind, old) {
  const c = old?.config || {};
  if (kind === 'schedule') {
    const at = scheduleChoice(c.schedule || '0 9 * * *');
    const how = choice(HOW, at.how);
    const time = h('input', { type: 'time', value: at.time || '09:00' });
    const day = choice(DAYS.map((text, i) => [String(i), text]), at.day || '1');
    const own = input(at.own, { class: 'mono', placeholder: '0 9 1 * *', maxLength: 200 });
    const rows = [field('Day', day), field('Time', time), field('Schedule', own, { hint: 'Five fields: minute, hour, day of the month, month, day of the week.' })];
    const show = () => {
      rows[0].hidden = how.value !== 'weekly';
      rows[1].hidden = !['daily', 'weekdays', 'weekly'].includes(how.value);
      rows[2].hidden = how.value !== 'own';
    };
    how.addEventListener('change', show);
    show();
    return { node: h('div', { class: 'trig-row' }, field('How often', how), rows), config: () => ({ schedule: scheduleText({ how: how.value, time: time.value || '09:00', day: day.value, own: own.value }) }) };
  }
  if (kind === 'folder') {
    const path = input(c.path || '~/Inbox', { maxLength: 1000 });
    return { node: field('Folder', path, { hint: 'A folder of the program that does the work. Only new files count, not changed ones. If the work itself puts new files there, it starts itself again, up to the limits below.' }), config: () => ({ path: path.value }) };
  }
  if (kind === 'push') {
    const url = input(c.url, { placeholder: 'https://example.com/team/project.git', maxLength: 500 });
    const branch = input(c.branch || 'main', { maxLength: 200 });
    const secret = secretInput(old);
    return {
      node: h('div', { class: 'stack' }, field('Address of the repository', url), field('Branch', branch), field('Access key, for a private repository', secret, { hint: 'One that may only read is enough.' })),
      config: () => ({ url: url.value, branch: branch.value }),
      secret: () => secret.value,
    };
  }
  if (kind === 'email') {
    const host = input(c.host, { placeholder: 'imap.example.com', maxLength: 253 });
    const port = h('input', { type: 'number', min: 1, max: 65535, value: c.port || 993 });
    const user = input(c.user, { placeholder: 'me@example.com', maxLength: 200 });
    const secret = secretInput(old);
    const folder = input(c.folder || 'INBOX', { maxLength: 200 });
    const sender = input(c.sender, { maxLength: 200 });
    const subject = input(c.subject, { maxLength: 200 });
    return {
      node: h('div', { class: 'stack' }, h('div', { class: 'trig-row' }, field('Mail server (IMAP)', host), field('Port', port)), field('Account', user),
        field('Password', secret, { hint: 'Many providers want an app password here. Cybertron only reads, and marks nothing as read.' }), field('Mail folder', folder),
        h('div', { class: 'trig-row' }, field('Only when the sender contains', sender), field('Only when the subject contains', subject)),
        h('p', { class: 'hint', text: 'The name of a sender can be faked. Do not rely on it.' })),
      config: () => ({ host: host.value, port: Number(port.value), user: user.value, folder: folder.value, sender: sender.value, subject: subject.value }),
      secret: () => secret.value,
    };
  }
  return { node: h('p', { class: 'hint', text: 'After saving you get a secret address. A form or a program in your network sends its fields there. This needs the connection for other devices, further down on this page.' }), config: () => ({}) };
}

function showAddress(answer) {
  const box = h('textarea', { rows: 3, readOnly: true, class: 'mono', spellcheck: false, value: answer.address || answer.path });
  const copy = button('Copy', { cls: 'small', onClick: async () => {
    box.select();
    try {
      await navigator.clipboard.writeText(box.value);
      toast('Copied.', { kind: 'ok' });
    } catch {
      toast('Press Ctrl+C or Cmd+C to copy it.');
    }
  } });
  const modal = openModal({
    title: 'The address of this form',
    body: h('div', { class: 'stack' }, h('p', { text: 'Whoever knows this address can start this trigger. It is shown only now. If it gets lost, make a new one.' }),
      answer.address ? null : h('p', { text: 'Switch on the connection for other devices and say how they reach this computer. What you see here comes after that address and its port.' }),
      field('Address', box),
      h('p', { class: 'hint', text: 'Send the fields with POST, as a form or as JSON, up to 64 KB. The certificate is made by this Cybertron, so a browser or program has to be told once to trust it.' }),
      h('div', { class: 'form-actions' }, copy)),
    actions: [button('Close', { cls: 'primary', onClick: () => modal.close() })],
  });
}

function editor(old, data, onSaved) {
  const name = input(old?.name, { maxLength: 80, placeholder: 'Morning report' });
  const kind = choice(Object.entries(KINDS), old?.kind, { disabled: Boolean(old) });
  const who = choice([...programList().map((p) => [`p${p.id}`, p.name]), ...data.units.map((u) => [`u${u.id}`, `Team ${u.name}${u.manager_id == null ? ' (has no manager)' : ''}`])],
    old ? (old.unit_id != null ? `u${old.unit_id}` : `p${old.program_id}`) : null);
  const task = h('textarea', { rows: 5, maxLength: 8000, value: old?.task || '', placeholder: 'Say what has to be done each time. What arrived is shown to the program too, as information and not as an order.' });
  const hour = h('input', { type: 'number', min: 1, max: data.limits.per_hour, value: old?.per_hour ?? 6 });
  const day = h('input', { type: 'number', min: 1, max: data.limits.per_day, value: old?.per_day ?? 24 });
  const slot = h('div');
  let source;
  const show = () => {
    source = sourceFields(kind.value, old);
    replace(slot, source.node);
  };
  kind.addEventListener('change', show);
  show();
  const save = button('Save', { cls: 'primary' });
  const modal = openModal({
    title: old ? 'Change the trigger' : 'New trigger',
    body: h('div', { class: 'stack' }, field('Name', name), field('What starts it', kind), slot, field('Who does the work', who, { hint: 'For a team, its manager starts.' }), field('The task', task),
      h('div', { class: 'trig-row' }, field('At most per hour', hour), field('At most per day', day))),
    actions: [button('Cancel', { cls: 'ghost', onClick: () => modal.close() }), save],
  });
  save.addEventListener('click', () => act(save, async () => {
    const target = Number(who.value.slice(1));
    const team = who.value[0] === 'u';
    const secret = source.secret?.();
    const body = { name: name.value, task: task.value, config: source.config(), per_hour: Number(hour.value), per_day: Number(day.value), program_id: team ? null : target, unit_id: team ? target : null, ...(secret ? { secret } : {}) };
    const answer = old ? await api.put(`/api/admin/triggers/${old.id}`, body) : await api.post('/api/admin/triggers', { ...body, kind: kind.value });
    modal.close();
    await onSaved();
    if (answer.path) showAddress(answer);
    else if (!old) toast('Saved. Switch it on when you are ready.', { kind: 'ok' });
  }));
  name.focus();
}

async function history(trigger) {
  const { runs } = await api.get(`/api/admin/triggers/${trigger.id}/runs`);
  const row = (run) => h('li', null,
    h('span', null, h('span', { class: ['badge', STATUS[run.status][1]], text: STATUS[run.status][0] }), h('span', { class: 'hint', title: fullTime(run.at), text: ` ${ago(run.at)}` })),
    h('span', { text: run.what }), run.error ? h('span', { class: 'hint', text: run.error }) : null);
  const modal = openModal({
    title: `${trigger.name}: what happened`,
    body: runs.length ? h('ul', { class: 'trig-runs' }, runs.map(row)) : empty('Nothing yet.'),
    actions: [button('Close', { cls: 'ghost', onClick: () => modal.close() })],
  });
}

export function mountTriggers(container) {
  const live = scope();
  let alive = true;
  let data = null;
  const list = h('ul', { class: 'dev-list' });
  const none = empty('No triggers yet. Until you add one and switch it on, nothing starts by itself here.');
  const slot = h('div', { class: 'stack' });
  const link = linkCard('Only web forms need it. Other triggers work without it.');
  const starter = (t) => {
    if (t.unit_id == null) return getProgram(t.program_id)?.name || 'its program';
    const manager = getProgram(t.starts_program_id);
    return `the manager of the team ${data.units.find((u) => u.id === t.unit_id)?.name || ''}${manager ? ` (${manager.name})` : ''}`;
  };

  const results = new Map(); // what a test said stays when the list is drawn again
  function row(t) {
    const result = results.get(t.id) || h('div', { role: 'status' });
    results.set(t.id, result);
    const sw = toggle({
      title: t.name,
      hint: `${describe(t)}, ${starter(t)} starts to work.`,
      info: ['While this is on, Cybertron looks for what you chose, and starts a run with your task when it happens. What was there before does not count.',
        'It changes nothing else. In such a run, every step that could reach something outside waits for your approval, also when the program normally does not ask.',
        'What arrives stays in the conversation of the program. Later runs that you start can read it and have the normal rights, so use a program of its own for mail and web forms from strangers.',
        'To undo it, switch it off. What is still waiting is dropped. A run that has begun goes on until it ends or you stop it.'],
      value: t.enabled,
      confirm: () => ({ title: `Turn on "${t.name}"?`, message: `${describe(t)}, ${starter(t)} gets this task, at most ${t.per_hour} times an hour and ${t.per_day} times a day:`, detail: t.task }),
      save: async (on) => {
        await api.put(`/api/admin/triggers/${t.id}`, { enabled: on });
        await read(true);
      },
    });
    const test = button('Test', { cls: 'small', title: `Test ${t.name}`, onClick: () => act(test, async () => {
      const answer = await api.post(`/api/admin/triggers/${t.id}/test`, {});
      replace(result, resultLine(answer.ok ? 'ok' : 'error', answer.next_at ? `${answer.text} ${fullTime(answer.next_at)}` : answer.text, 'Nothing was started.'));
    }) });
    const remove = button('Delete', { cls: 'ghost danger small', title: `Delete ${t.name}`, onClick: async () => {
      if (!(await confirmDialog({ title: `Delete "${t.name}"?`, message: 'Its list of what happened goes too. The flight recorder keeps the runs.', confirmLabel: 'Delete', danger: true }))) return;
      await act(remove, () => api.del(`/api/admin/triggers/${t.id}`));
      await read(true);
    } });
    const fresh = t.kind === 'form' ? button('New address', { cls: 'ghost small', onClick: async () => {
      if (!(await confirmDialog({ title: 'Make a new address?', message: 'The old one stops working at once.', confirmLabel: 'Make it' }))) return;
      await act(fresh, async () => showAddress(await api.post(`/api/admin/triggers/${t.id}/address`, {})));
    } }) : null;
    const past = button('What happened', { cls: 'small', title: `What happened with ${t.name}`, onClick: () => act(past, () => history(t)) });
    const facts = [t.last ? `Last: ${t.last.what}, ${ago(t.last.at)}. ${STATUS[t.last.status][0]}.` : 'It has not started anything yet.', t.last?.error,
      t.waiting ? `${t.waiting} waiting.` : '', t.enabled && t.next_at ? `Next: ${fullTime(t.next_at)}.` : ''];
    return h('li', { class: 'trig-item', 'data-key': t.id }, sw.node, t.problem ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: t.problem })) : null,
      h('p', { class: 'hint', text: facts.filter(Boolean).join(' ') }), result,
      h('div', { class: 'form-actions' }, test, past, fresh,
        button('Edit', { icon: 'edit', cls: 'small', title: `Edit ${t.name}`, onClick: () => editor(t, data, () => read(true)) }), remove));
  }
  let shown = '';
  async function read(force = false) {
    const got = await api.get('/api/admin/triggers');
    if (!alive) return got;
    data = got;
    add.disabled = !programList().length;
    const key = JSON.stringify(got.triggers);
    if (key !== shown || force === true) {
      shown = key;
      keepPlace(list, () => replace(list, got.triggers.map(row)));
    }
    none.hidden = got.triggers.length > 0;
    return got;
  }
  const add = button('Add a trigger', { icon: 'plus', cls: 'primary', onClick: () => data && editor(null, data, () => read(true)) });
  replace(container, page('Triggers', 'Let work start by itself when something happens.',
    h('section', { class: 'card stack' }, h('div', { class: 'section-head' }, h('div', null, h('h2', { text: 'Your triggers' }), h('p', { class: 'hint', text: 'A new trigger is off until you switch it on.' })), add), slot), link.node));
  loaded(slot, read, () => [list, none], () => alive);
  live.on('admin.triggers', debounce(() => {
    if (alive) read().catch(() => {});
  }, 400));
  return {
    destroy() {
      alive = false;
      link.destroy();
      live.dispose();
      replace(container);
    },
  };
}
