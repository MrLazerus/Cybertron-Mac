// Settings > Phones (SPEC section 13.9): pair a phone for alerts and approvals.

import { api } from '../api.js';
import { h, button, replace } from '../dom.js';
import { act, toast } from '../modal.js';
import { page } from './common.js';
import { deviceList, linkCard, pairDialog } from './devices.js';

export function mountPhones(container) {
  const link = linkCard('Lets paired phones get alerts, approve, deny and stop.');
  const list = deviceList('phone', {
    none: 'No phone is paired.',
    extra: (device) => {
      const test = button('Send a test alert', { cls: 'linkish', onClick: () => act(test, async () => {
        const { sent } = await api.post(`/api/admin/phones/${device.id}/test`, {});
        list.read().catch(() => {});
        toast(sent ? 'Sent. It should appear on the phone now.' : 'The phone is not connected right now, so nothing was sent.', { kind: sent ? 'ok' : 'info' });
      }) });
      return h('p', null, test);
    },
  });
  const pair = button('Pair a phone', { icon: 'plus', cls: 'primary', onClick: () => act(pair, () => pairDialog('phone', {
    title: 'Pair a phone',
    steps: ['Open the Cybertron app on the phone and choose "Pair".', 'Enter the link below.', 'Compare the number on the phone with the one shown here, and confirm.'],
  })) });
  replace(container, page('Phones', 'Approve, deny or stop from your phone.',
    h('section', { class: 'card stack' }, h('div', { class: 'callout' }, h('p', { text: 'The apps for iPhone and Android are not out yet. This is the part they will connect to, so there is nothing to pair yet, unless you have an app of your own.' }))),
    link.node,
    h('section', { class: 'card stack' }, h('div', { class: 'section-head' }, h('div', null, h('h2', { text: 'Paired phones' }),
      h('p', { class: 'hint', text: 'A phone can answer one question at a time, stop a program, and stop everything. It cannot change settings, allow a tool for good, or switch the kill switch off.' })), pair), list.node)));
  return {
    destroy() {
      link.destroy();
      list.destroy();
      replace(container);
    },
  };
}
