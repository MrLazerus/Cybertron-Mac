// Settings > Stored secrets: how API keys and passwords are kept, and what to do when they cannot be read. Also the
// button in the top bar that leads here, and the switch of a resource with its explanation.

import { api, errorText } from '../api.js';
import { add, h, button, icon, replace, busy } from '../dom.js';
import { state, scope, on, setSecrets } from '../store.js';
import { confirmDialog, toast, toastError } from '../modal.js';
import { nextId } from '../forms.js';
import { KEEP_HINT, KEEP_INFO, KEEP_TITLE, keepQuestion, secretPlace, secretsAlert, secretsSummary, webOrigin } from '../secrets-model.js';

export async function refreshSecrets() {
  setSecrets(await api.get('/api/secrets'));
}

/** The button in the top bar: only there when the user has something to do. */
export function initSecretsIndicator(btn, { openSettings }) {
  function refresh() {
    const text = secretsAlert(state.secrets);
    btn.hidden = !text;
    replace(btn, icon('key'), h('span', { class: 'btn-label', text }));
    btn.setAttribute('aria-label', `${text}. Open Settings, Stored secrets`);
  }
  btn.addEventListener('click', () => openSettings('secrets'));
  on('secrets', refresh);
  refresh();
}

/**
 * A small ⓘ and the text it opens. A real button, so that it works with a keyboard, a screen reader and touch; the text
 * is in the page, not in a tooltip. rows: [[heading, text]]. Returns {btn, panel}: the panel goes after the control.
 */
export function infoButton(about, rows) {
  const panel = h('div', { class: 'info-panel', id: nextId('info'), role: 'region', 'aria-label': `About: ${about}`, hidden: true },
    h('dl', null, rows.map(([name, text]) => h('div', null, h('dt', { text: name }), h('dd', { text })))));
  const btn = h('button', {
    type: 'button', class: 'info-btn', text: 'ⓘ', 'aria-label': `About: ${about}`, 'aria-expanded': 'false', 'aria-controls': panel.id,
  });
  const show = (open) => {
    panel.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
  };
  btn.addEventListener('click', () => show(panel.hidden));
  for (const node of [btn, panel]) {
    node.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape' || panel.hidden) return;
      e.preventDefault(); // not the dialog around it
      e.stopPropagation();
      show(false);
      btn.focus();
    });
  }
  return { btn, panel };
}

/**
 * "Keep the secrets from the program" of one resource. draft: {location, keep}. onChange runs after a confirmed change.
 * hold(work) runs the question so that the list is not loaded anew meanwhile; current() says if the draft is still the
 * one on the page. Returns {node, refresh()}; refresh after the location changed.
 */
export function keepSwitch(draft, onChange, { hold = (work) => work(), current = () => true } = {}) {
  const input = h('input', { type: 'checkbox', checked: draft.keep, id: nextId('keep') });
  const hint = h('span', { class: 'hint', id: `${input.id}-hint` });
  input.setAttribute('aria-describedby', hint.id);
  const info = infoButton(KEEP_TITLE, KEEP_INFO);
  function refresh() {
    const possible = Boolean(webOrigin(draft.location));
    input.disabled = !possible && !draft.keep;
    hint.textContent = draft.keep && possible ? `Used only for requests to ${webOrigin(draft.location)}.` : KEEP_HINT;
  }
  input.addEventListener('change', () => hold(async () => {
    const wanted = input.checked;
    input.checked = draft.keep; // until it is confirmed
    if (!(await confirmDialog(keepQuestion(wanted, draft.location)))) {
      input.focus();
      return;
    }
    if (!current()) {
      toast('Nothing was changed, because the list was saved or loaded again in the meantime. Please switch it once more.', { kind: 'error' });
      return;
    }
    draft.keep = wanted;
    input.checked = wanted;
    refresh();
    onChange();
    input.focus();
  }));
  refresh();
  const node = h('div', { class: 'keep-block' },
    h('div', { class: 'keep-row' },
      h('label', { class: 'toggle-row' },
        h('span', { class: 'switch' }, input, h('span', { class: 'switch-track' })),
        h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: KEEP_TITLE }), hint)),
      info.btn),
    info.panel);
  return { node, refresh };
}

const ICONS = { ok: 'check', warn: 'warn', error: 'warn' };

export function mountSecrets(container) {
  const subs = scope();
  const status = h('div', { role: 'status' });
  const todo = h('div', { class: 'stack' });
  let dead = false;

  const places = (list) => h('ul', { class: 'secret-places' }, list.map((one) => h('li', { text: secretPlace(one) })));

  async function giveUp(btn) {
    const none = !state.secrets.unreadable.length;
    const yes = await confirmDialog(none ? {
      title: 'Start over with a new key?',
      message: 'No API key or password is stored at the moment, so nothing is removed. New ones can be saved again when Cybertron has a new key.',
      detail: 'If Cybertron was only started without its key, start it with its usual shortcut instead.',
      confirmLabel: 'Start over',
    } : {
      title: 'Remove the locked secrets?',
      message: 'The API keys and passwords in the list are removed for good, and you have to enter them again.',
      detail: 'Do this only if their key is really gone. If Cybertron was only started without it, start it with its usual shortcut instead: then nothing is lost.',
      confirmLabel: 'Remove them',
      danger: true,
    });
    if (!yes) return;
    try {
      const res = await busy(btn, () => api.post('/api/secrets/reset', { confirm: true }));
      setSecrets(res);
      toast(none ? 'Done. If new secrets cannot be saved yet, start Cybertron once with its usual shortcut.' : 'Removed. Enter them again in the places listed here.', { kind: 'ok' });
    } catch (err) {
      toastError(err);
    }
  }

  function render() {
    if (dead) return;
    const secrets = state.secrets;
    const summary = secretsSummary(secrets);
    replace(status, h('div', { class: ['test-result', `is-${summary.kind}`] }, icon(ICONS[summary.kind]),
      h('div', null, h('p', { class: 'test-title', text: summary.title }), h('p', { text: summary.text }))));
    replace(todo);
    if (secrets.unreadable.length) {
      const btn = button('Remove them and enter them again', { icon: 'trash', cls: 'danger' });
      btn.addEventListener('click', () => giveUp(btn));
      add(todo, h('div', { class: 'card stack' }, h('h3', { text: 'These cannot be read at the moment' }), places(secrets.unreadable),
        h('div', null, btn)));
    } else if (secrets.state === 'locked') {
      const btn = button('Start over with a new key', { icon: 'restart' });
      btn.addEventListener('click', () => giveUp(btn));
      add(todo, h('div', { class: 'card stack' }, h('h3', { text: 'Nothing is stored that could be lost' }),
        h('p', { class: 'hint', text: 'If the key is really gone, Cybertron can begin with a new one.' }), h('div', null, btn)));
    }
    if (secrets.lost.length) {
      const btn = button('I have entered them', { icon: 'check' });
      btn.addEventListener('click', async () => {
        try {
          setSecrets(await busy(btn, () => api.post('/api/secrets/seen', {})));
        } catch (err) {
          toastError(err);
        }
      });
      add(todo, h('div', { class: 'card stack' }, h('h3', { text: 'Enter these again' }),
        h('p', { class: 'hint', text: 'They were removed because they could not be read. Enter them under LLM providers, Shared resources or the Resources tab of the program.' }),
        places(secrets.lost), h('div', null, btn)));
    }
  }

  add(container, h('div', { class: 'secrets-view scroll-view stack' },
    h('div', { class: 'card stack' }, h('h2', { text: 'Stored secrets' }),
      h('p', { class: 'hint', text: 'API keys of providers, secret variables of resources, and headers of MCP servers. Cybertron encrypts them without any setup. How it stands:' }),
      status),
    todo,
    h('div', { class: 'card stack' }, h('h3', { text: 'Good to know' }),
      h('ul', { class: 'secret-notes' }, [
        'No page shows a stored secret again. You can only replace or remove it.',
        'Once they are encrypted, a copy of the database does not contain readable secrets. On another computer they have to be entered again.',
        'A program can read the secret variables of its resources, because its commands need them. For a resource with a web address you can switch on "Keep the secrets from the program" there.',
        'Where the value of a stored secret would show up in a chat, it says "[secret NAME hidden]" instead, and "[secret hidden]" in logs and the audit log. Not looked for: values of fewer than 8 characters, and ones that look like a word, a path, a web address or a user name.',
      ].map((text) => h('li', { text }))))));
  subs.on('secrets', render);
  render();
  refreshSecrets().catch((err) => {
    if (!dead && !state.secrets.known) replace(status, h('p', { class: 'error-text', text: errorText(err) }));
  });
  return {
    destroy() {
      dead = true;
      subs.dispose();
    },
  };
}
