// Settings > Machines (SPEC section 13.8): other computers that do jobs for this one, and the other way round.

import { api } from '../api.js';
import { h, ago, button, bytes, debounce, icon, replace } from '../dom.js';
import { act, confirmDialog, openModal } from '../modal.js';
import { field, nextId } from '../forms.js';
import { getProgram, programList, scope } from '../store.js';
import { empty, keepPlace, loaded, page, toggle } from './common.js';
import { deviceList, linkCard, pairDialog } from './devices.js';

const STATUS = { queued: ['Waiting for a machine', 'badge-pin'], sent: ['Sent', 'badge-memory'], running: ['Running', 'badge-memory'], done: ['Done', 'badge-user'], failed: ['Failed', 'badge-off'], cancelled: ['Cancelled', 'badge-off'] };
const OPEN = ['queued', 'sent', 'running'];
const WORKER = { off: 'Not connected', connected: 'Connected. Waiting for jobs.', waiting: 'Waiting for your confirmation on the other computer.', problem: 'There is a problem.', removed: 'Removed by the other computer.' };
const PLATFORM = {
  lima: 'This Cybertron runs inside a virtual machine on your Mac, and only this Mac can reach it. So other computers and phones cannot connect to it yet. It can work for another Cybertron, see below.',
  wsl: 'This Cybertron runs inside Windows (WSL), and by default only this PC can reach it. So other computers and phones cannot connect to it unless Windows passes the port on. It can work for another Cybertron, see below.',
};

const programSelect = (value, none) => {
  const select = h('select', null, none ? h('option', { value: '', text: none }) : null, programList().map((p) => h('option', { value: String(p.id), text: p.name })));
  if (value != null) select.value = String(value);
  return select;
};

function describe(device) {
  const info = device.info || {};
  const parts = [info.gpu ? `Graphics card: ${info.gpu}` : 'No graphics card known', info.cpus ? `${info.cpus} processors` : '', info.memory_total ? `${bytes(info.memory_free || 0)} of ${bytes(info.memory_total)} memory free` : ''];
  return h('p', { class: 'hint', text: parts.filter(Boolean).join(', ') });
}

/** A new job: written here, confirmed, and only then sent. */
function newJob(machines, onDone) {
  const title = h('input', { type: 'text', maxLength: 120, placeholder: 'Train the small model' });
  const text = h('textarea', { rows: 6, maxLength: 20000, placeholder: 'Say everything the program on the other computer needs to know. It cannot see your conversations.' });
  const machine = h('select', null, h('option', { value: '', text: 'Any that is free' }), machines.map((m) => h('option', { value: String(m.id), text: m.name })));
  const gpu = h('input', { type: 'checkbox', id: nextId('job-gpu') });
  const program = programSelect(null, 'No program');
  const files = h('textarea', { rows: 2, class: 'mono', spellcheck: false, placeholder: 'data/train.csv' });
  const filesField = field('Files to send along, one per line', files, { hint: 'From the home folder of that program. Up to 20 files of 200 MB.' });
  const showFiles = () => {
    filesField.hidden = !program.value;
  };
  program.addEventListener('change', showFiles);
  showFiles();
  const go = button('Continue', { cls: 'primary' });
  const modal = openModal({
    title: 'New job for another machine',
    body: h('div', { class: 'stack' }, field('Title', title), field('What has to be done', text), field('Machine', machine),
      h('label', { class: 'mach-check', for: gpu.id }, gpu, h('span', { text: 'Needs a graphics card' })),
      field('Program that gets the result files', program, { hint: 'They go to the folder jobs in its home.' }), filesField),
    actions: [button('Cancel', { cls: 'ghost', onClick: () => modal.close() }), go],
  });
  go.addEventListener('click', () => act(go, async () => {
    if (!text.value.trim()) {
      text.focus();
      throw new Error('Write what has to be done first.');
    }
    const list = program.value ? files.value.split('\n').map((line) => line.trim()).filter(Boolean) : [];
    const where = machine.value ? machine.selectedOptions[0].textContent : 'any of your machines';
    if (!(await confirmDialog({ title: 'Send this job?', message: `It goes to ${where}${list.length ? `, with ${list.length} ${list.length === 1 ? 'file' : 'files'}` : ''}. A program there starts to work on it.`, confirmLabel: 'Send' }))) return;
    await api.post('/api/admin/machines/jobs', { title: title.value, text: text.value, machine_id: machine.value ? Number(machine.value) : null, needs_gpu: gpu.checked, program_id: program.value ? Number(program.value) : null, files: list });
    modal.close();
    onDone();
  }));
  title.focus();
}

async function showJob(id) {
  const { job } = await api.get(`/api/admin/machines/jobs/${id}`);
  const modal = openModal({
    title: `Job ${job.id}: ${job.title}`,
    body: h('div', { class: 'stack' }, h('p', null, h('span', { class: ['badge', STATUS[job.status][1]], text: STATUS[job.status][0] }), h('span', { class: 'hint', text: job.done_by_name ? ` on ${job.done_by_name}` : '' })),
      job.error ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: job.error })) : null,
      h('h3', { text: 'What was asked' }), h('pre', { class: 'mach-text', text: job.text }),
      job.result ? [h('h3', { text: 'Result' }), h('pre', { class: 'mach-text', text: job.result })] : null,
      job.out_files.length ? h('p', { text: `Files in jobs/${job.id}/results of ${getProgram(job.program_id)?.name || 'its program'}: ${job.out_files.join(', ')}` }) : null),
    actions: [button('Close', { cls: 'ghost', onClick: () => modal.close() })],
  });
}

/** "This computer works for another Cybertron". */
function workerCard(read) {
  const body = h('div', { class: 'stack' });
  let shown = '';
  let typed = null; // the field for the link, while the form is on the page
  function draw(worker) {
    const key = JSON.stringify(worker);
    // What the user is writing stays, until this computer is paired.
    if (key === shown || (!worker.paired && typed && (typed.value.trim() || body.contains(document.activeElement)))) return;
    shown = key;
    keepPlace(body, () => build(worker));
  }
  function build(worker) {
    typed = null;
    if (!worker.paired) {
      const link = h('textarea', { rows: 3, class: 'mono', spellcheck: false, placeholder: 'cybertron://pair?…' });
      typed = link;
      const name = h('input', { type: 'text', maxLength: 60, value: worker.computer });
      const program = programSelect(null);
      const go = button('Connect', { cls: 'primary', type: 'submit' });
      const form = h('form', { class: 'stack' }, field('Pairing link from the other Cybertron', link), field('Name of this computer', name),
        field('Program that does the jobs', program, { hint: 'Best is one that you add only for this. Jobs run in its sandbox, with its model and its approvals.' }), h('div', { class: 'form-actions' }, go));
      form.addEventListener('submit', (e) => {
        e.preventDefault();
        act(go, async () => {
          if (!(await confirmDialog({ title: 'Let another Cybertron use this computer?', message: 'Its jobs are done here by the program you chose, and use this computer and its AI model. You can stop that at any time.', confirmLabel: 'Connect' }))) return;
          await api.post('/api/admin/machines/worker/pair', { link: link.value.trim(), name: name.value.trim(), program_id: program.value ? Number(program.value) : null });
          await read();
        });
      });
      replace(body, worker.state === 'removed' || worker.problem ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: worker.problem })) : null,
        programList().length ? form : empty('Add a program first. It will do the jobs.'));
      return;
    }
    const program = programSelect(worker.program_id, worker.program_id == null ? 'Choose a program' : '');
    program.addEventListener('change', () => act(button(''), () => api.put('/api/admin/machines/worker', { program_id: Number(program.value) })));
    const sw = toggle({
      title: 'Take jobs from the other Cybertron',
      hint: `${worker.address}: ${worker.problem || WORKER[worker.state] || ''}`,
      info: ['While this is on, the other Cybertron can give jobs to one program of this computer. Each job was approved there first.', 'The rules, the sandbox and the approvals of this computer apply to them. Nothing else here can be seen or changed from there.', 'To undo it, switch it off. A job that is running is stopped.'],
      value: worker.on,
      confirm: { title: 'Take jobs again?', message: 'The other Cybertron can then give jobs to this computer.' },
      save: (on) => api.put('/api/admin/machines/worker', { on }),
    });
    const leave = button('Disconnect', { cls: 'ghost danger small', onClick: async () => {
      if (!(await confirmDialog({ title: 'Disconnect from the other Cybertron?', message: 'A job that is running is stopped. To connect again you need a new link.', confirmLabel: 'Disconnect', danger: true }))) return;
      await act(leave, () => api.del('/api/admin/machines/worker'));
      await read();
    } });
    replace(body, worker.number ? h('div', { class: 'callout' }, h('p', { text: `Confirm this computer in the other Cybertron. It must show the number ${worker.number}.` })) : null, sw.node,
      worker.job ? h('p', { role: 'status', text: `Working on: ${worker.job.title}` }) : null, field('Program that does the jobs', program), h('div', { class: 'form-actions' }, leave));
  }
  return { node: h('section', { class: 'card stack' }, h('div', null, h('h2', { text: 'This computer as a worker' }), h('p', { class: 'hint', text: 'Let another Cybertron of yours give jobs to this computer.' })), body), draw };
}

export function mountMachines(container) {
  const live = scope();
  let alive = true;
  let machines = [];
  const link = linkCard('Lets other computers connect to this one to fetch jobs.');
  const list = deviceList('machine', { none: 'No other machine is paired.', extra: describe });
  const jobs = h('ul', { class: 'dev-list' });
  const noJobs = empty('No jobs yet.');
  const where = h('div');
  const slot = h('div', { class: 'stack' });
  const pair = button('Add a machine', { icon: 'plus', cls: 'primary', onClick: () => act(pair, () => pairDialog('machine', {
    title: 'Add a machine',
    steps: ['Install Cybertron on the other computer, and open Settings > Machines there.', 'Under "This computer as a worker", paste the link below.', 'Compare the two numbers, and confirm here.'],
  })) });
  const create = button('New job', { icon: 'plus', onClick: () => newJob(machines, read) });
  const row = (job) => {
    const [text, cls] = STATUS[job.status] || STATUS.failed;
    const cancel = OPEN.includes(job.status) ? button('Cancel', { cls: 'ghost small', title: `Cancel job ${job.id}`, onClick: async () => {
      if (job.status !== 'queued' && !(await confirmDialog({ title: 'Cancel this job?', message: `${job.done_by_name || 'The other machine'} stops working on it, and what it has done so far is lost.`, confirmLabel: 'Cancel the job', cancelLabel: 'Keep it', danger: true }))) return;
      await act(cancel, () => api.post(`/api/admin/machines/jobs/${job.id}/cancel`, {}));
      await read();
    } }) : null;
    const look = button('Open', { cls: 'small', title: `Open job ${job.id}`, onClick: () => act(look, () => showJob(job.id)) });
    return h('li', { class: 'dev-item', 'data-key': job.id }, h('div', { class: 'dev-words' }, h('p', { class: 'dev-name', text: job.title }),
      h('p', null, h('span', { class: ['badge', cls], text }), h('span', { class: 'hint', text: ` Asked by ${job.asked_by}, ${ago(job.created_at)}${job.done_by_name ? `, on ${job.done_by_name}` : ''}` })),
      job.error ? h('p', { class: 'hint', text: job.error }) : null),
    h('div', { class: 'dev-actions' }, look, cancel));
  };
  const worker = workerCard(() => read());
  async function read() {
    const data = await api.get('/api/admin/machines');
    if (!alive) return data;
    machines = data.machines;
    create.disabled = !machines.length;
    keepPlace(jobs, () => replace(jobs, data.jobs.map(row)));
    noJobs.hidden = data.jobs.length > 0;
    replace(where, PLATFORM[data.platform] ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: PLATFORM[data.platform] })) : null);
    worker.draw(data.worker);
    return data;
  }
  replace(container, page('Machines', 'Let other computers do some of the work.', where, link.node,
    h('section', { class: 'card stack' }, h('div', { class: 'section-head' }, h('div', null, h('h2', { text: 'Paired machines' }), h('p', { class: 'hint', text: 'Each is another Cybertron. A job runs there in a program with its own sandbox.' })), pair), list.node),
    h('section', { class: 'card stack' }, h('div', { class: 'section-head' }, h('div', null, h('h2', { text: 'Jobs' }), h('p', { class: 'hint', text: 'Every job needs your yes: here, or on the approval card when a program asks for one.' })), create), slot),
    worker.node));
  loaded(slot, read, () => [jobs, noJobs], () => alive);
  const later = debounce(() => alive && read().catch(() => {}), 300);
  live.on('admin.machines', later);
  live.on('admin.devices', later);
  return {
    destroy() {
      alive = false;
      link.destroy();
      list.destroy();
      live.dispose();
      replace(container);
    },
  };
}
