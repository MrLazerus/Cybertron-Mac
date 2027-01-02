// Settings > Updates (SPEC section 12): what is installed, looking for a new version, and the upgrade with
// its progress and result. The state is polled, not pushed, because the server restarts in the middle. What is
// said about it comes from ../update-texts.js.

import { api, errorText } from '../api.js';
import { h, button, icon, replace, busy, fullTime, clockTime, parseTime } from '../dom.js';
import { on, state } from '../store.js';
import { confirmDialog, openModal, toast, toastError } from '../modal.js';
import { featureToggle } from '../feature-toggle.js';
import { segmented, commandLine, nextId } from '../forms.js';
import {
  checkResult, doing, installerLine, launcherText, onHost, plainVersion, platformName, policyHelp, progressRows,
  resultOf, runningHelp, shellHint, shortCommit, spaceNote, waitText, WEB_SWITCH, webSwitchQuestion,
} from '../update-texts.js';

const ACTIVE_MS = 2000;
const IDLE_MS = 10000; // an upgrade can also be started in another browser
const LONG_GONE_MS = 5 * 60 * 1000; // no answer for this long is more than a restart
const RECENT_MS = 60 * 60 * 1000; // a result stays at the top for this long

// How long to wait for an answer: a port forward can take a connection although no server is there.
const ANSWER_MS = 10000;
const LOOK_MS = 30000; // the server asks root what is allowed, which can take 20 s
const ACT_MS = 60000;
const CHECK_MS = 3 * 60 * 1000; // the server waits for GitHub
const within = (ms) => ({ signal: AbortSignal.timeout(ms) });

const LOG_COMMAND = 'sudo journalctl --no-pager -n 50 -u cybertron-update';

const ICONS = { ok: 'check', info: 'clock', warn: 'warn', error: 'warn' };

function notice(kind, title, ...more) {
  return h('div', { class: ['test-result', kind === 'info' ? '' : `is-${kind}`] }, icon(ICONS[kind]),
    h('div', null, h('p', { class: 'test-title', text: title }), more));
}

const paragraph = (text, cls = '') => (text ? h('p', { class: cls, text }) : null);

const fact = (name, value, title = null) => h('div', null, h('dt', { text: name }), h('dd', { title, text: value || 'unknown' }));

function programList(running) {
  return h('ul', { class: 'update-programs' }, running.map((p) => h('li', null, h('strong', { text: p.name }), `: ${doing(p)}`)));
}

/** Ask before anything starts. Resolves with the new status, or null when nothing was started. */
function askForUpgrade(info, check) {
  return new Promise((resolve) => {
    const to = check.version;
    const from = info.installed.version;
    let running = info.running;
    let started = null;
    let sending = false; // closing the dialog now would look like a cancellation, and would not be one
    const what = h('div', { class: 'stack' });
    const error = h('p', { class: 'field-error', role: 'alert' });
    const ok = button(`Upgrade to ${to}`, { icon: 'download', cls: 'primary' });
    const cancel = button('Not now', { cls: 'ghost' });
    const choice = segmented('What about the programs that are working?', [
      ['wait', 'Wait for them'], ['stop', 'Stop them'],
    ], 'wait', () => explain());
    const help = h('p', { class: 'hint', role: 'status' });
    const explain = () => { help.textContent = runningHelp(choice.value, running); };
    const text = h('p', { class: 'modal-text', id: nextId('upgrade'), text: `Cybertron ${from} will be replaced by ${to}. The page loses its connection for a short time while the server restarts, and then goes on by itself.` });

    function drawRunning() {
      explain();
      replace(what, running.length ? [
        h('p', { text: running.length === 1 ? 'One program is working:' : `${running.length} programs are working:` }),
        programList(running), choice.node, help] : null);
    }
    drawRunning();

    const modal = openModal({
      title: `Upgrade to version ${to}?`,
      cls: 'modal-sm upgrade-modal',
      describedBy: text.id,
      guard: () => !sending,
      body: h('div', { class: 'stack' }, text,
        h('ul', { class: 'update-points' },
          h('li', { text: 'While the upgrade runs, nothing can be changed and no program works.' }),
          h('li', { text: `If it fails, Cybertron goes back to version ${from} by itself, and to the data from just before the upgrade.` }),
          h('li', { text: 'The programs, their files and your settings are kept.' }),
          spaceNote(info.storage) ? h('li', { text: spaceNote(info.storage) }) : null),
        what, error),
      actions: [cancel, ok],
      onClose: () => resolve(started),
    });
    cancel.addEventListener('click', () => modal.close());
    ok.addEventListener('click', async () => {
      await busy(ok, async () => {
        error.textContent = '';
        sending = true;
        cancel.disabled = true;
        try {
          const body = { tag: check.tag, confirm: true, running: running.length ? choice.value : 'refuse' };
          started = (await api.post('/api/update/apply', body, within(ACT_MS))).status;
        } catch (err) {
          error.textContent = err.status ? errorText(err) : 'There was no answer. The upgrade may still start; this page shows it then.';
          try { // a program may have started to work since the dialog was opened, or an upgrade
            const next = await api.get('/api/update', within(LOOK_MS));
            if (next.status.active) {
              started = next.status;
              if (err.status) toastError(err);
            }
            running = next.running;
            drawRunning();
          } catch {
            // the error above says enough
          }
        }
        sending = false;
        cancel.disabled = false;
      });
      if (started) modal.close();
      else ok.focus(); // a disabled button loses the focus
    });
    cancel.focus();
  });
}

export function mountUpdates(container) {
  let dead = false;
  let timer = 0;
  let info = null; // GET /api/update
  let status = null; // GET /api/update/status, newer than info.status
  let sawIt = false; // this page has seen the upgrade whose result is there now
  let checked = false; // somebody has pressed Check here
  let checking = false;
  let due = false; // GET /api/update has not worked since it was needed, so `info` can be old
  let lostSince = 0;
  const drawn = new Map(); // element → what it shows: a part is only built again when that changes

  const spoken = h('p', { class: 'sr-only', role: 'status' }); // one short sentence when something changes
  const now = h('div', { class: 'update-part', tabIndex: -1 });
  const installed = h('div', { class: 'update-part' });
  const checkBtn = button('Check for updates', { icon: 'search', onClick: () => check() });
  const cancelBtn = button('Cancel the upgrade', { icon: 'close', cls: 'warn', onClick: () => cancel() });
  const checkHint = h('p', { class: 'hint' });
  const findings = h('div', { class: 'stack' });
  const releases = h('div', { class: 'update-part' }, h('div', { class: 'card stack' },
    h('h2', { text: 'New versions' }), h('div', { class: 'update-check' }, checkBtn, checkHint), findings));
  const earlier = h('div', { class: 'update-part' });
  // Built once: a switch that is made again while somebody uses it loses the focus and its open text.
  const webSwitch = featureToggle({
    ...WEB_SWITCH,
    ask: () => confirmDialog(webSwitchQuestion(state.auth)),
    apply: async (on) => {
      const { policy } = await api.post('/api/update/web', on ? { on, confirm: true } : { on }, within(ACT_MS));
      if (info) info.policy = policy;
      render();
      return policy.allowed;
    },
  });
  const allow = h('div', { class: 'update-part', hidden: true }, h('div', { class: 'card stack' }, webSwitch.node));
  const root = h('div', { class: 'account scroll-view' }, h('div', { class: 'state-block' }, h('span', { class: 'spinner' }), h('p', { text: 'Loading' })));
  const problem = h('p'); // why nothing could be loaded
  const trouble = h('div', { class: 'state-block is-error' }, icon('warn', 'big'), problem,
    h('div', { class: 'state-actions' }, button('Try again', { icon: 'restart', onClick: () => loop() })));
  container.append(root);

  function draw(node, key, build) {
    const text = JSON.stringify(key);
    if (drawn.get(node) === text) return;
    drawn.set(node, text);
    const content = build();
    node.hidden = Array.isArray(content) ? !content.some(Boolean) : !content;
    replace(node, content);
  }

  /** What had the keyboard focus is gone or was disabled for a moment: go on next to where it was. */
  function refocus(wanted = null) {
    const here = document.activeElement;
    const usable = (node) => root.contains(node) && !node.disabled && !node.closest('[hidden]');
    if (dead || usable(here) || (here !== document.body && !root.contains(here))) return;
    if (wanted && usable(wanted)) wanted.focus();
    else (now.hidden ? checkBtn : now).focus();
  }

  // --- progress, wait and result ---

  function cancel() {
    return busy(cancelBtn, async () => {
      try {
        take((await api.post('/api/update/cancel', {}, within(ACT_MS))).status);
      } catch (err) {
        toastError(err);
        if (!dead) await poll();
      }
    }).then(() => refocus(cancelBtn));
  }

  /** A command of the grid machine: what it is for, where it is run, and the command to copy. */
  function hostCommand(before, command) {
    const host = onHost(command, info.installed.platform);
    return [paragraph(`${before} ${host.where}:`), commandLine(host.command)];
  }

  function shellFor(text) {
    const hint = shellHint(text, info.installed.platform);
    return hint ? [paragraph(hint.text, 'hint'), commandLine(hint.command)] : null;
  }

  function waiting() {
    const running = status.running || [];
    const until = running.length ? `If they have not finished by ${clockTime(status.deadline)}, the upgrade is cancelled. ` : '';
    return h('div', { class: 'card stack' },
      h('h2', { text: `Upgrade to ${plainVersion(status.tag)} is waiting` }),
      paragraph(status.resumed ? 'The server was restarted in the meantime. The upgrade is still planned.' : ''),
      running.length ? [h('p', { text: 'It starts when these programs have finished:' }), programList(running)]
        : h('p', { text: waitText(status) }),
      h('p', { class: 'hint', text: `${until}Until then no new work starts.${
        running.length ? ' The kill switch ends their work, so the upgrade starts then too.' : ''}` }),
      h('div', { class: 'form-actions' }, cancelBtn));
  }

  function step(row) {
    const sign = { done: () => icon('check'), now: () => h('span', { class: 'spinner small' }), failed: () => icon('warn') }[row.state];
    const said = { done: 'Done: ', failed: 'Not finished: ' }[row.state]; // the signs are only for the eye
    return h('li', { class: ['update-step', `is-${row.state}`], 'aria-current': row.state === 'now' ? 'step' : null },
      h('span', { class: 'update-sign' }, sign ? sign() : null),
      h('span', null, said ? h('span', { class: 'sr-only', text: said }) : null, row.label));
  }

  const longGone = () => Boolean(lostSince) && Date.now() - lostSince > LONG_GONE_MS;

  function progress() {
    const line = installerLine(status);
    return h('div', { class: 'card stack' },
      h('h2', { text: `Upgrading to ${plainVersion(status.tag) || 'the new version'}` }),
      h('ol', { class: 'update-steps' }, progressRows(status).map(step)),
      paragraph(line, 'hint mono update-line'),
      longGone() ? notice('warn', 'The server has not answered for some minutes',
        paragraph('If this does not change, restart the machine with the grid. An upgrade that was interrupted then finishes or goes back by itself.'))
        : lostSince ? h('p', { class: 'update-restart' }, h('span', { class: 'spinner small' }), 'Restarting. This page goes on by itself.') : null,
      status.interrupted ? [notice('warn', 'The upgrade was interrupted',
        paragraph('Nobody is working on it any more. Restart the machine with the grid, or run the command below. Cybertron then finishes the upgrade, or goes back to the version from before with its data. Until then nothing can be changed here.')),
      hostCommand('Run this', status.command)]
        : [longGone() || status.command
          ? hostCommand('To see what has happened so far, run this', status.command || LOG_COMMAND) : null,
        h('p', { class: 'hint', text: 'Nothing can be changed until it has finished. You can close this page; the upgrade goes on.' })]);
  }

  function result(live) {
    const r = resultOf(status);
    if (!r) return null;
    const stale = state.pageVersion && status.installed !== state.pageVersion;
    const when = fullTime(status.finished_at);
    return h('div', { class: 'card stack' },
      h('h2', { text: live ? 'Result of the upgrade' : 'Last upgrade' }),
      notice(r.kind, r.title,
        paragraph(r.text, 'update-message'),
        r.warnings.length ? h('ul', { class: 'update-points' }, r.warnings.map((text) => h('li', { text }))) : null,
        h('p', { class: 'hint', text: [`Version ${status.installed} is installed.`, when && `Finished: ${when}.`].filter(Boolean).join(' ') })),
      r.details.length ? h('details', { class: 'advanced' },
        h('summary', { text: 'Technical details' }),
        h('ul', { class: 'update-points' }, r.details.map((text) => h('li', { text })))) : null,
      status.command ? hostCommand('To see why, run this', status.command) : shellFor([r.text, ...r.warnings].join(' ')),
      stale ? h('div', { class: 'form-actions' }, h('span', { class: 'hint', text: 'This page is still the one from before.' }),
        button('Reload', { icon: 'restart', cls: 'primary', onClick: () => window.location.reload() })) : null);
  }

  // --- what is installed, and what there is ---

  function installedCard() {
    const i = info.installed;
    const note = launcherText(info.launcher);
    return h('div', { class: 'card stack' },
      h('h2', { text: 'Installed' }),
      h('dl', { class: 'facts' },
        fact('Version', i.version),
        fact('Commit', shortCommit(i.commit), i.commit),
        fact('Installed', fullTime(i.installed_at)),
        fact('Runs on', platformName(i.platform))),
      note ? h('div', { class: 'callout' }, icon('terminal'), h('div', null, h('p', { text: note.text }), commandLine(note.command))) : null);
  }

  async function check() {
    let failure = null;
    await busy(checkBtn, async () => {
      checking = true;
      checked = true; // until an upgrade begins or ends in the meantime
      spoken.textContent = ''; // so that the same answer is said again
      try {
        await api.post('/api/update/check', {}, within(CHECK_MS));
      } catch (err) {
        failure = err;
      }
      if (dead) return;
      try {
        await refresh(); // a check that failed is in there too
      } catch (err) {
        failure = failure || err;
      }
      checking = false;
      render();
    });
    if (dead) return;
    refocus(checkBtn);
    // not in there: no check was made, because of the limit or a lost connection
    if (failure && info.last_check?.message !== errorText(failure)) toastError(failure);
  }

  /** Why this release cannot be had any more; '' when it can. */
  function gone(check) {
    if (status.active) return 'An upgrade was started in the meantime, so this one was not.';
    if (!info.policy.allowed) return `Nothing was started. ${info.policy.reason}`;
    const last = info.last_check;
    return last && last.outcome === 'available' && last.tag === check.tag ? ''
      : 'Something has changed since this page was loaded, so nothing was started. Check for updates again.';
  }

  function upgradeButton(check) {
    const btn = button(`Upgrade to ${check.version}`, { icon: 'download', cls: 'primary' });
    btn.addEventListener('click', async () => {
      try {
        await busy(btn, refresh); // which programs are working now, and whether this can still be had
      } catch (err) {
        if (dead) return;
        toastError(err);
        refocus(btn);
        return;
      }
      if (dead) return;
      if (gone(check)) {
        toast(gone(check));
        refocus(checkBtn);
        return;
      }
      const started = await askForUpgrade(info, check);
      if (dead) return;
      if (started) take(started);
      else render();
      refocus(btn);
    });
    return btn;
  }

  function foundParts() {
    const found = checkResult(info.last_check);
    const policy = policyHelp(info.policy);
    const off = !policy && !info.policy.allowed;
    checkBtn.classList.toggle('primary', !found);
    checkHint.textContent = found ? `Last check: ${fullTime(info.last_check.at)}`
      : 'Asks GitHub for the newest release and checks its signature. GitHub is not contacted before you press the button.';
    return [
      found ? notice(found.kind, found.title, paragraph(found.text),
        found.manual ? paragraph('How to do that is in the README, under "Updating".', 'hint') : null,
        found.released ? h('p', { class: 'hint', text: `Released ${found.released}. Valid until ${found.validUntil}.` }) : null) : null,
      found && found.notes ? [h('h3', { class: 'label', text: 'Release notes' }),
        h('pre', { class: 'update-notes', tabIndex: 0, role: 'region', 'aria-label': 'Release notes', text: found.notes })] : null,
      policy ? h('div', { class: 'callout' }, icon('shield'), h('div', null,
        h('p', { class: 'test-title', text: policy.title }), h('p', { text: policy.text }), shellFor(policy.text))) : null,
      found && found.tag && off ? paragraph(`To install it, switch on "${WEB_SWITCH.title}" below.`) : null,
      found && found.tag && info.policy.allowed ? h('div', { class: 'form-actions' }, upgradeButton(info.last_check)) : null,
    ];
  }

  // --- keeping it current ---

  function whatToSay(live) {
    if (status.active) {
      if (status.state === 'waiting') return 'The upgrade is waiting to start';
      if (status.interrupted) return 'The upgrade was interrupted';
      if (lostSince) return longGone() ? 'The server has not answered for some minutes' : 'The server is restarting';
      return progressRows(status).find((row) => row.state === 'now')?.label;
    }
    return checked ? checkResult(info.last_check)?.title : live ? resultOf(status)?.title : '';
  }

  function render() {
    if (dead || !info) return;
    if (root.firstChild !== spoken) replace(root, spoken, now, installed, releases, allow, earlier);
    const focused = root.contains(document.activeElement) ? document.activeElement : null;
    const finished = parseTime(status.finished_at);
    const live = sawIt || Boolean(finished && Math.abs(Date.now() - finished.getTime()) < RECENT_MS);
    const since = lostSince ? longGone() : null;
    draw(now, [status.active || live ? { ...status, heartbeat: '', starts_in: Boolean(status.starts_in) } : null, since], () => {
      if (status.active) return status.state === 'waiting' ? waiting() : progress();
      return live ? result(true) : null;
    });
    draw(earlier, [status.active || live ? null : { ...status, heartbeat: '' }], () => (status.active || live ? null : result(false)));
    draw(installed, [info.installed, info.launcher], installedCard);
    allow.hidden = !info.policy.can_switch; // also during an upgrade: it can always be switched off
    if (webSwitch.input.getAttribute('aria-busy') !== 'true') webSwitch.set(info.policy.allowed);
    releases.hidden = status.active;
    if (!status.active) {
      draw(findings, [info.last_check, info.policy, info.installed.platform, state.auth], foundParts);
    }
    if (focused) refocus(focused);
    const text = checking && !status.active ? '' : whatToSay(live) || '';
    if (spoken.textContent !== text) spoken.textContent = text;
  }

  function take(next) {
    const begins = next.active && !status?.active;
    if (begins || next.finished_at !== status?.finished_at) checked = false; // now the upgrade is what there is to say
    status = next;
    if (begins) {
      sawIt = true;
      schedule();
    }
    render();
  }

  function schedule() {
    window.clearTimeout(timer);
    if (!dead) timer = window.setTimeout(loop, status?.active || (info && due) ? ACTIVE_MS : IDLE_MS);
  }

  async function refresh() {
    due = true;
    const next = await api.get('/api/update', within(LOOK_MS));
    if (dead) return;
    if (!next?.status) throw new Error('The answer of the Grid broke off. Try again.');
    due = false;
    info = next;
    take(next.status);
  }

  async function poll() {
    try {
      const next = await api.get('/api/update/status', within(ANSWER_MS));
      if (dead) return;
      lostSince = 0;
      // another version may be installed now, also by an upgrade that this page did not see
      const old = due || status.active || next.installed !== info.installed.version
        || (next.web_upgrades !== undefined && next.web_upgrades !== info.policy.allowed); // somebody used the switch
      if (old && !next.active) { // during an upgrade that can wait for the end, and the progress must not wait for it
        await refresh().catch(() => { // still due, so the next poll tries again
          if (!dead) take(next);
        });
      } else {
        take(next);
      }
    } catch (err) {
      if (dead || !status.active) return; // the page itself shows that the connection is gone
      lostSince = err.status >= 400 && err.status < 500 ? 0 : lostSince || Date.now(); // with a 4xx the server is there
      render();
    }
  }

  async function loop() {
    window.clearTimeout(timer);
    if (info) await poll();
    else await load();
    schedule();
  }

  async function load() {
    try {
      await refresh();
    } catch (err) {
      if (dead) return;
      problem.textContent = errorText(err);
      if (root.firstChild !== trouble) replace(root, trouble);
    }
  }

  // The server is back after a restart: upgrades can be switched on now, and what the last check found is forgotten.
  const offResync = on('resync', () => {
    if (info) refresh().catch(() => {}); // the next poll tries again
  });

  loop();
  return {
    destroy() {
      dead = true;
      offResync();
      window.clearTimeout(timer);
    },
  };
}
