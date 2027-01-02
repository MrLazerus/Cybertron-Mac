// The connection for other devices, and pairing (SPEC section 13.7). Shared by Machines, Phones and Triggers.

import { api } from '../api.js';
import { h, ago, button, debounce, icon, replace } from '../dom.js';
import { act, confirmDialog, openModal, toast } from '../modal.js';
import { field } from '../forms.js';
import { scope } from '../store.js';
import { keepPlace, loaded, resultLine, toggle } from './common.js';

const LOCAL = ['localhost', '127.0.0.1', '[::1]'];

/** The switch for the encrypted connection and the address of this computer. why: what this page needs it for. */
export function linkCard(why) {
  const live = scope();
  let alive = true;
  const slot = h('div', { class: 'stack' });
  const note = h('div', { role: 'status' });
  const address = h('input', { type: 'text', spellcheck: false, autocomplete: 'off', maxLength: 253, placeholder: '192.168.1.20' });
  const save = button('Save', { cls: 'small', type: 'submit' });
  const form = h('form', { class: 'dev-address' }, field('How other devices reach this computer', address, { hint: 'Its name or number in your network. You find it in the network settings of this computer.' }), save);
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    act(save, async () => show((await api.put('/api/admin/devices/settings', { address: address.value.trim() })).link), { success: 'Saved.' });
  });
  const sw = toggle({
    title: 'Connection for other devices',
    hint: why,
    info: [
      'Cybertron then also listens on one more port, for devices you have paired. Everything on it is encrypted. Your pages and settings cannot be reached there.',
      'A device needs a code from this page and your confirmation before it can do anything. Programs cannot reach this port.',
      'To undo it, switch it off. Paired devices are then cut off at once, and work again when you switch it on.',
    ],
    confirm: { title: 'Turn on the connection for other devices?', message: 'Devices in your network can then reach this computer on one more port. Only those you have paired can do anything there.' },
    save: async (on) => {
      const { link } = await api.put('/api/admin/devices/settings', { on, ...(on && !address.value && !LOCAL.includes(location.hostname) ? { address: location.hostname } : {}) });
      show(link);
      if (on && !link.running) throw new Error(link.problem || 'The connection could not be opened.');
    },
  });
  function show(link) {
    sw.set(link.on);
    if (document.activeElement !== address) address.value = link.address;
    form.hidden = !link.on;
    replace(note, link.on && link.problem ? resultLine('error', 'The connection is not open', link.problem)
      : link.on && !link.address ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('p', { text: 'Say below how other devices reach this computer. Until then nothing can be paired.' }))
        : link.on ? h('p', { class: 'hint', text: `Open on port ${link.port}.` }) : null);
  }
  const read = () => api.get('/api/admin/devices').then((data) => data.link);
  loaded(slot, read, (link) => {
    show(link);
    return [sw.node, note, form];
  }, () => alive);
  live.on('admin.devices', debounce(() => read().then((link) => alive && show(link), () => {}), 300));
  return {
    node: h('section', { class: 'card stack' }, h('h2', { text: 'Connection' }), slot),
    destroy() {
      alive = false;
      live.dispose();
    },
  };
}

/** Shows the code for pairing, and waits for the device. kind: phone | machine. */
export async function pairDialog(kind, { title, steps }) {
  const live = scope();
  const data = await api.post('/api/admin/devices/code', { kind });
  const link = h('textarea', { rows: 4, readOnly: true, class: 'mono', value: data.link, spellcheck: false });
  const copy = button('Copy', { cls: 'small', onClick: async () => {
    link.select();
    try {
      await navigator.clipboard.writeText(data.link);
      toast('Copied.', { kind: 'ok' });
    } catch {
      toast('Press Ctrl+C or Cmd+C to copy it.');
    }
  } });
  const state = h('div', { role: 'status' }, h('p', { class: 'hint', text: 'Waiting for the device. The link works once, for 10 minutes.' }));
  const modal = openModal({
    title,
    body: h('div', { class: 'stack' }, h('ol', { class: 'dev-steps' }, steps.map((text) => h('li', { text }))), field('Pairing link', link), h('div', { class: 'form-actions' }, copy), state),
    actions: [button('Close', { cls: 'ghost', onClick: () => modal.close() })],
    onClose: () => live.dispose(),
  });
  live.on('admin.devices', async () => {
    const { devices } = await api.get('/api/admin/devices');
    const found = devices.find((d) => d.kind === kind && d.status === 'waiting');
    if (found) replace(state, resultLine('ok', `"${found.name}" has answered`, `Close this, and confirm it if it shows the number ${found.number}.`));
  });
}

/** The list of paired devices. extra(device) → more nodes. Returns {node, destroy, read}. */
export function deviceList(kind, { none, extra = () => null }) {
  const live = scope();
  let alive = true;
  const list = h('ul', { class: 'dev-list' });
  const slot = h('div', { class: 'stack' });
  const nothing = h('p', { class: 'empty admin-empty', text: none });
  function row(device) {
    const waiting = device.status === 'waiting';
    const confirm = waiting ? button('Confirm', { icon: 'check', cls: 'primary small', onClick: () => act(confirm, async () => {
      await api.post(`/api/admin/devices/${device.id}/confirm`, {});
      await read();
    }) }) : null;
    const remove = button(waiting ? 'Refuse' : 'Remove', { cls: 'ghost danger small', title: `${waiting ? 'Refuse' : 'Remove'} ${device.name}`, onClick: async () => {
      if (!waiting && !(await confirmDialog({ title: `Remove "${device.name}"?`, message: 'It is cut off at once. To use it again, pair it again.', confirmLabel: 'Remove', danger: true }))) return;
      await act(remove, () => api.del(`/api/admin/devices/${device.id}`));
      await read();
    } });
    return h('li', { class: ['dev-item', waiting ? 'is-waiting' : ''], 'data-key': device.id },
      h('div', { class: 'dev-words' }, h('p', { class: 'dev-name', text: device.name }),
        waiting ? h('p', { text: `Wants to be paired. Confirm only if it shows the number ${device.number}.` })
          : h('p', { class: 'hint' }, h('span', { class: ['badge', device.online ? 'badge-user' : 'badge-off'], text: device.online ? 'Connected' : 'Not connected' }),
            h('span', { text: device.last_seen ? ` Last seen ${ago(device.last_seen)}` : ' Never seen since it was paired' })),
        waiting ? null : extra(device)),
      h('div', { class: 'dev-actions' }, confirm, remove));
  }
  async function read() {
    const { devices } = await api.get('/api/admin/devices');
    if (!alive) return null;
    const mine = devices.filter((d) => d.kind === kind);
    keepPlace(list, () => replace(list, mine.map(row)));
    nothing.hidden = mine.length > 0;
    return mine;
  }
  loaded(slot, read, () => [list, nothing], () => alive);
  live.on('admin.devices', debounce(() => read().catch(() => {}), 200));
  // Whether a device is connected, and its free memory, change without an event.
  const again = setInterval(() => read().catch(() => {}), 20000);
  return {
    node: slot,
    read,
    destroy() {
      alive = false;
      clearInterval(again);
      live.dispose();
    },
  };
}
