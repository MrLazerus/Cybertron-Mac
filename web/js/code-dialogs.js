// Dialogs of the Code tab: a new session, the model and its context, earlier sessions, and the rules.

import { api, errorText } from './api.js';
import { ago, busy, button, h, icon, replace, statusChip } from './dom.js';
import { confirmDialog, openModal, promptDialog, toast, toastError } from './modal.js';
import {
  RULE_ACTIONS, RULE_EFFECTS, contextText, folderName, groupModels, judgeModel, modelKey, num, rulesProblem, sessionTitle,
} from './code-model.js';

let seq = 0;

/**
 * The list of models, with what each can read at once, and a warning about the chosen one.
 * Returns {root, choice() → {provider_id, model, accept_unknown_context} or null while it cannot be used}.
 */
function modelChooser({ models, min, chosen, onChange, openSettings }) {
  const name = `code-model-${(seq += 1)}`;
  const extra = []; // other models of a provider, loaded when asked for
  let picked = chosen || null;
  let accepted = false;
  const list = h('div', { class: 'code-models', role: 'radiogroup', 'aria-label': 'Model' });
  const notice = h('div', { role: 'status' });
  const all = () => models.concat(extra);

  function item(option) {
    const { state } = judgeModel(option, min);
    const key = modelKey(option);
    const input = h('input', { type: 'radio', name, value: key, checked: key === modelKey(picked), onChange: () => {
      picked = option;
      accepted = false;
      refresh();
    } });
    return h('label', { class: ['code-model', `is-${state}`] }, input,
      h('span', { class: 'code-model-text' }, h('strong', { text: option.model }),
        h('span', { class: 'hint', text: `${option.provider_name} · ${contextText(option)}` })),
      state === 'small' ? h('span', { class: 'badge badge-off', text: 'Too small' }) : state === 'unknown' ? h('span', { class: 'badge', text: 'Unknown' })
        : h('span', { class: 'badge badge-user', text: 'Fits' }));
  }

  function moreButton(provider) {
    const btn = button(`More models of ${provider.provider_name}`, { cls: 'ghost small', icon: 'plus' });
    btn.addEventListener('click', async () => {
      try {
        const res = await busy(btn, () => api.get(`/api/providers/${provider.provider_id}/models`));
        const known = new Set(all().map(modelKey));
        for (const model of res?.models || []) {
          const option = { ...provider, model, context_tokens: null, assumed: false, fits: null, is_default: false };
          if (typeof model === 'string' && !known.has(modelKey(option))) extra.push(option);
        }
        provider.loaded = true;
        render();
      } catch (err) {
        toastError(err, 'The list of models could not be loaded');
      }
    });
    return btn;
  }

  function render() {
    const groups = groupModels(all(), min);
    const part = (title, options) => (options.length ? [h('p', { class: 'label', text: title }), options.map(item)] : null);
    const providers = new Map();
    for (const option of models) if (!providers.has(option.provider_id)) providers.set(option.provider_id, option);
    replace(list, part(`${num(min)} tokens or more`, groups.ok), part('Context size unknown', groups.unknown), part('Too small for coding', groups.small),
      h('div', { class: 'form-actions' }, Array.from(providers.values()).filter((p) => !p.loaded).map(moreButton)));
  }

  function refresh() {
    const about = judgeModel(picked, min);
    if (about.state === 'ok') {
      replace(notice);
    } else {
      const anyFits = groupModels(all(), min).ok.length > 0;
      const accept = h('input', { type: 'checkbox', checked: accepted, onChange: () => {
        accepted = accept.checked;
        onChange?.();
      } });
      replace(notice, h('div', { class: 'callout callout-warn' }, icon('warn'), h('div', null,
        h('strong', { text: about.title }),
        h('p', { text: about.text }),
        about.state === 'small' && !anyFits ? h('p', { text: `None of your models is known to have ${num(min)} tokens or more. Add one in Settings, LLM providers.` }) : null,
        about.state === 'unknown' ? h('label', { class: 'code-accept' }, accept, h('span', { text: `I know that it can read at least ${num(min)} tokens. Use it.` })) : null,
        about.state === 'none' || (about.state === 'small' && !anyFits) ? button('Open LLM providers', { icon: 'settings', onClick: openSettings }) : null)));
    }
    onChange?.();
  }

  render();
  refresh();
  return {
    root: h('div', { class: 'code-chooser' }, notice, models.length ? list : null),
    choice() {
      const { state } = judgeModel(picked, min);
      if (state !== 'ok' && !(state === 'unknown' && accepted)) return null;
      return { provider_id: picked.provider_id, model: picked.model, accept_unknown_context: accepted };
    },
  };
}

/** One dialog around the chooser. submit(choice) may throw; then the dialog stays and says why. */
function chooserDialog({ title, intro = '', before = null, confirmLabel, overview, chosen, openSettings, submit }) {
  return new Promise((resolve) => {
    let result = null;
    const ok = button(confirmLabel, { cls: 'primary' });
    const cancel = button('Cancel', { cls: 'ghost' });
    const error = h('p', { class: 'field-error', role: 'alert' });
    let chooser = null;
    const check = () => {
      ok.disabled = !chooser?.choice();
    };
    let modal = null;
    chooser = modelChooser({ models: overview.models, min: overview.min_context_tokens, chosen, onChange: () => check(), openSettings: () => {
      modal.close();
      openSettings();
    } });
    check();
    modal = openModal({
      title,
      body: [intro ? h('p', { class: 'modal-text', text: intro }) : null, before, h('h3', { text: 'Model' }), chooser.root, error],
      actions: [cancel, ok],
      onClose: () => resolve(result),
    });
    cancel.addEventListener('click', () => modal.close());
    ok.addEventListener('click', async () => {
      const choice = chooser.choice();
      if (!choice) return;
      error.textContent = '';
      try {
        result = await busy(ok, () => submit(choice));
        modal.close();
      } catch (err) {
        error.textContent = errorText(err);
      }
    });
  });
}

/** Resolves with the new session, or null. */
export function newSessionDialog({ programId, overview, openSettings, last = null }) {
  const folder = h('input', { type: 'text', value: last?.folder ?? overview.default_folder, autocomplete: 'off', spellcheck: false, maxlength: 1000 });
  let mode = 'build';
  const modes = h('div', { class: 'seg', role: 'group', 'aria-label': 'How to start' }, modeButtons(() => mode, (next) => {
    mode = next;
  }).all);
  const wanted = last && overview.models.find((o) => o.provider_id === last.provider_id && o.model === last.model);
  return chooserDialog({
    title: 'New coding session',
    confirmLabel: 'Start session',
    overview,
    openSettings,
    chosen: wanted || overview.default,
    before: h('div', { class: 'stack' },
      h('label', { class: 'field' }, h('span', { class: 'label', text: 'Project folder' }), folder,
        h('span', { class: 'hint', text: 'Inside the program’s home folder. It is created if it does not exist. Write . for the whole home folder.' })),
      h('div', { class: 'field' }, h('span', { class: 'label', text: 'Start in' }), modes,
        h('span', { class: 'hint', text: 'Build: the agent changes files and runs commands. Plan: it only reads, and tells you what it would do. You can switch at any time.' }))),
    submit: async (choice) => (await api.post(`/api/programs/${programId}/code/sessions`, { folder: folder.value.trim() || '.', mode, ...choice })).session,
  });
}

/** reason: why the dialog opens by itself (the server refused the model), or ''. Resolves with the session, or null. */
export function modelDialog({ programId, overview, session, openSettings, reason = '' }) {
  const current = overview.models.find((o) => o.provider_id === session.provider_id && o.model === session.model)
    || (session.provider_id && overview.models.some((o) => o.provider_id === session.provider_id)
      ? { ...overview.models.find((o) => o.provider_id === session.provider_id), model: session.model, context_tokens: null, assumed: false, fits: null } : null);
  const listed = !current || overview.models.includes(current) ? overview : { ...overview, models: overview.models.concat(current) };
  return chooserDialog({
    title: 'Model of this session',
    intro: reason || 'The conversation stays. The next step uses the new model.',
    confirmLabel: 'Use this model',
    overview: listed,
    openSettings,
    chosen: current || overview.default,
    submit: async (choice) => (await api.put(`/api/programs/${programId}/code/sessions/${session.id}`, choice)).session,
  });
}

/** Build and plan as two buttons. get() → mode; set(mode) is called on a click. Returns {all, refresh}. */
export function modeButtons(get, set) {
  const make = (mode, label, title) => h('button', { type: 'button', text: label, title, dataset: { mode }, onClick: () => {
    set(mode);
    refresh();
  } });
  const all = [make('build', 'Build', 'The agent changes files and runs commands'), make('plan', 'Plan', 'The agent only reads, and tells you what it would do')];
  function refresh() {
    for (const btn of all) {
      btn.classList.toggle('is-on', btn.dataset.mode === get());
      btn.setAttribute('aria-pressed', String(btn.dataset.mode === get()));
    }
  }
  refresh();
  return { all, refresh };
}

/** Earlier sessions. getSessions() → list; onOpen(id); a deletion arrives as an event. Returns {refresh, close}. */
export function historyDialog({ programId, getSessions, currentId, onOpen, onClose }) {
  const list = h('ul', { class: 'code-history' });
  const modal = openModal({ title: 'Coding sessions', body: list, onClose });
  const path = (session) => `/api/programs/${programId}/code/sessions/${session.id}`;

  function item(session) {
    const rename = button('Rename', { icon: 'edit', iconOnly: true, cls: 'ghost small', onClick: async () => {
      const title = await promptDialog({ title: 'Rename session', label: 'Name', value: session.title, confirmLabel: 'Rename',
        validate: (text) => (text.length > 200 ? 'At most 200 characters.' : '') });
      if (title == null) return;
      try {
        await api.put(path(session), { title });
      } catch (err) {
        toastError(err, 'Renaming failed');
      }
    } });
    const remove = button('Delete', { icon: 'trash', iconOnly: true, cls: 'danger ghost small', onClick: async () => {
      const sure = await confirmDialog({ title: 'Delete this session?', message: `“${sessionTitle(session)}” and its list of changes are deleted. This cannot be undone.`,
        detail: 'The files in the project folder stay as they are.', confirmLabel: 'Delete', danger: true });
      if (!sure) return;
      try {
        await api.del(path(session));
      } catch (err) {
        toastError(err, 'Deleting failed');
      }
    } });
    return h('li', { class: ['code-history-item', session.id === currentId() ? 'is-on' : ''] },
      h('button', { type: 'button', class: 'code-history-open', 'aria-current': session.id === currentId() ? 'true' : null, onClick: () => {
        modal.close();
        onOpen(session.id);
      } }, h('strong', { text: sessionTitle(session) }),
      h('span', { class: 'hint', text: `${folderName(session.folder)} · ${session.model} · ${ago(session.updated_at)}` })),
      session.status === 'idle' ? null : statusChip(session.status), rename, remove);
  }

  const none = h('li', null, h('p', { class: 'hint', text: 'There are no sessions yet.' }));
  let rows = new Map(); // session id → {key, el}

  /** A session at work changes all the time: only rows that look different are made again, and the focus stays. */
  function refresh() {
    const next = new Map();
    for (const session of getSessions()) {
      const key = JSON.stringify([session.title, session.folder, session.model, session.status, ago(session.updated_at), session.id === currentId()]);
      const old = rows.get(session.id);
      next.set(session.id, old?.key === key ? old : { key, el: item(session) });
    }
    const active = document.activeElement;
    const [at] = Array.from(rows).filter(([, row]) => row.el.contains(active)).map(([id, row]) => [id, Array.from(row.el.querySelectorAll('button')).indexOf(active)]);
    rows = next;
    const els = rows.size ? Array.from(rows.values(), (row) => row.el) : [none];
    const now = Array.from(list.children);
    if (els.length === now.length && els.every((el, i) => el === now[i])) return;
    replace(list, els);
    if (at) rows.get(at[0])?.el.querySelectorAll('button')[at[1]]?.focus({ preventScroll: true });
  }
  refresh();
  return { refresh, close: modal.close };
}

/** What the agent may do without asking. Resolves with the saved rules, or null. */
export function rulesDialog({ programId, rules: saved, askMode }) {
  return new Promise((resolve) => {
    let result = null;
    const rules = saved.map((rule) => ({ ...rule }));
    const rows = h('ol', { class: 'code-rules' });
    const error = h('p', { class: 'field-error', role: 'alert' });
    const select = (rule, key, options, label) => {
      const el = h('select', { 'aria-label': label, onChange: () => {
        rule[key] = el.value;
      } }, options.map(([value, text]) => h('option', { value, text })));
      el.value = rule[key];
      return el;
    };

    function render(focus = null) {
      replace(rows, rules.length ? rules.map((rule, i) => {
        const input = h('input', { type: 'text', value: rule.pattern, maxlength: 1000, spellcheck: false, autocomplete: 'off', placeholder: 'for example: npm run *',
          'aria-label': `Rule ${i + 1}: which commands or files`, onInput: () => {
            rule.pattern = input.value;
          } });
        const move = (by) => {
          rules.splice(i + by, 0, rules.splice(i, 1)[0]);
          render(i + by);
        };
        const up = button(`Move rule ${i + 1} up`, { icon: 'chevron', iconOnly: true, cls: 'ghost small code-up', disabled: i === 0, onClick: () => move(-1) });
        const down = button(`Move rule ${i + 1} down`, { icon: 'chevron', iconOnly: true, cls: 'ghost small code-down', disabled: i === rules.length - 1, onClick: () => move(1) });
        const li = h('li', { class: 'code-rule' }, select(rule, 'effect', RULE_EFFECTS, `Rule ${i + 1}: answer`),
          select(rule, 'action', RULE_ACTIONS, `Rule ${i + 1}: what`), input, h('span', { class: 'code-rule-move' }, up, down,
            button(`Remove rule ${i + 1}`, { icon: 'trash', iconOnly: true, cls: 'danger ghost small', onClick: () => {
              rules.splice(i, 1);
              render(Math.min(i, rules.length - 1));
            } })));
        if (focus === i) window.setTimeout(() => input.focus(), 0);
        return li;
      }) : h('li', { class: 'hint', text: 'There are no rules yet.' }));
    }
    render();

    const save = button('Save rules', { cls: 'primary' });
    const cancel = button('Cancel', { cls: 'ghost' });
    const dirty = () => JSON.stringify(rules) !== JSON.stringify(saved);
    let asking = false;
    const modal = openModal({
      title: 'What the agent may do',
      cls: 'modal-lg',
      guard: () => {
        if (!dirty()) return true;
        if (!asking) {
          asking = true;
          confirmDialog({ title: 'Discard your changes?', message: 'The rules were changed and not saved.', confirmLabel: 'Discard', danger: true }).then((yes) => {
            asking = false;
            if (yes) modal.close();
          });
        }
        return false;
      },
      body: [
        h('ul', { class: 'code-facts' },
          h('li', { text: askMode ? 'This program asks before every command and every change to a file. You can change that in its Settings tab, under approval mode.'
            : 'Commands and changes inside the sandbox run without asking. You can change that in the program’s Settings tab, under approval mode.' }),
          h('li', { text: 'Anything that leaves Cybertron always asks: pushing, publishing, downloading and installing packages, and every other use of the network. A rule can forbid it, but not allow it.' }),
          h('li', { text: 'These always ask as well, whatever the rules say: reading saved keys and logins, changing files outside the project folder with a command, and changing files that other tools run later, such as start files of the shell and git hooks.' }),
          h('li', { text: 'The rules in Settings, under Rules, count here too, when they are for this program. They can forbid something or ask you, whatever the rules below say.' })),
        h('h3', { text: 'Your own rules' }),
        h('p', { class: 'hint', text: 'The last rule that fits decides, so put general rules first and exceptions below. * stands for anything: “npm run *”, “src/*”, “*.env”.' }),
        h('details', { class: 'code-rules-more' }, h('summary', { text: 'What the rules cover, and what they do not' }), h('ul', { class: 'code-facts' },
          h('li', { text: 'A rule about a command looks at every part of a line: after &&, inside sh -c, and behind sudo or env.' }),
          h('li', { text: 'While you have a rule with “Ask me” or “Never” for commands, a line that Cybertron cannot read for certain asks you. Examples are names put together from variables, or a script that comes in from another command.' }),
          h('li', { text: 'Rules about files count for the agent’s file tools, and for writing to a file with > or >>. A command that names such a file in another way asks you, also where the rule says “Never”: Cybertron cannot tell what the command does with it.' }),
          h('li', { text: 'Allowing a command does not allow it to write files with > or >>. That needs its own rule for changing files.' }),
          h('li', { text: 'A program that is started can open files without naming them. “make test” or a script may read a file that a rule forbids. To keep something from the agent for certain, do not put it in this program’s home folder.' }))),
        rows,
        h('div', null, button('Add a rule', { icon: 'plus', onClick: () => {
          rules.push({ action: 'shell', pattern: '', effect: 'ask' });
          render(rules.length - 1);
        } })),
        error],
      actions: [cancel, save],
      onClose: () => resolve(result),
    });
    cancel.addEventListener('click', () => modal.close());
    save.addEventListener('click', async () => {
      const problem = rulesProblem(rules);
      error.textContent = problem;
      if (problem) return;
      try {
        result = (await busy(save, () => api.put(`/api/programs/${programId}/code/rules`, { rules, was: saved }))).rules;
        toast('The rules are saved. They count from the next step on.', { kind: 'ok' });
        modal.close();
      } catch (err) {
        error.textContent = errorText(err);
      }
    });
  });
}
