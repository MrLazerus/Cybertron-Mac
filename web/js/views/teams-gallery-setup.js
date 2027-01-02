// Setting up a ready-made team (name, place, models, internet), watching it being made, and what to do next.

import { api, errorText, listOf } from '../api.js';
import { h, button, busy, debounce, icon, parseTime, replace, storage } from '../dom.js';
import { avatar } from '../avatars.js';
import { field, modelField, nextId, providerSelect, segmented } from '../forms.js';
import { infoToggle } from '../info.js';
import { toast, toastError } from '../modal.js';
import { emit, getProgram, scope, state } from '../store.js';
import { plural } from '../teams-model.js';
import {
  INTERNET_INFO, codingRoles, codingText, countText, createView, leadOf, linksToConfirm, nameList, optionalInfo, optionalRoles, placeOf, placeOptions, placesText,
  progressView, resourcesBody, roleBadges, rolesOf,
} from '../templates-model.js';
import { fitBadge, pageHead, tickRow, variantPicker } from './teams-gallery-parts.js';
import { patchList, setText } from './teams-parts.js';
import { switchOnDialog } from './teams-org-dialogs.js';

const urlOf = (team, what) => `/api/templates/${encodeURIComponent(team.id)}/${what}`;

/** A provider and a model. Returns {node, value, refresh(), confirm(btn, isOpen)}. */
function modelChoice(start, onChange) {
  const provider = providerSelect(start ? start.provider_id : null);
  const model = modelField(start ? start.model : '', { onChange });
  model.setProvider(provider.value);
  provider.node.addEventListener('change', () => {
    model.setProvider(provider.value);
    onChange();
  });
  return {
    node: h('div', { class: 'form-grid' }, field('Model provider', provider.node), model.node),
    get value() {
      return { provider_id: provider.value, model: model.value };
    },
    refresh() {
      provider.refresh();
      model.setProvider(provider.value);
    },
    confirm: (btn, isOpen) => model.confirm(btn, isOpen),
  };
}

/** The set-up page of a team. The gallery keeps it while it is open, so that going to the test drive loses nothing. */
export function setupPage(gallery, team) {
  const subs = scope();
  let variant = gallery.variant;
  let optional = [];
  let internet = Boolean(team.internet);
  let perRole = false;
  let fit = null;
  let fitProblem = '';
  let asked = 0;
  let gone = false;
  let sent = null; // the team this form has made, until the form is opened again
  const own = new Map(); // role id → modelChoice() of the roles with a model of their own

  const picker = variantPicker(variant, (next) => {
    gallery.setVariant(next);
    setVariant(next);
  });
  const head = pageHead(team, { title: `Set up ${team.name}`, text: team.description, back: () => gallery.openDetail(team), side: picker.node });

  // --- name and place ---
  const name = h('input', { type: 'text', maxLength: 60, autocomplete: 'off', value: team.name });
  const nameProblem = h('p', { class: 'field-error', role: 'alert' });
  const place = h('select');
  const groupLabel = gallery.data.groups.find((g) => g.id === team.group)?.label || team.group;
  // Left out: the unit of the group. null: the user has chosen the top.
  let wantedPlace = gallery.actions.parentId === undefined ? 'group' : String(gallery.actions.parentId ?? '');
  place.addEventListener('change', () => {
    wantedPlace = place.value;
  });
  /** units: null while nobody knows them. The place the user has chosen stays chosen then. */
  const fillPlaces = (units) => {
    const options = placeOptions(units || [], groupLabel);
    if (!options.some(([value]) => value === wantedPlace)) {
      if (units) wantedPlace = 'group'; // the unit is gone
      else options.push([wantedPlace, 'Below the unit you chose']);
    }
    replace(place, options.map(([value, text]) => h('option', { value, text })));
    place.value = wantedPlace;
  };
  const placeProblem = h('div', { class: 'callout callout-warn', hidden: true }, icon('warn'), h('div', null,
    h('p', { text: 'Your units could not be loaded, so the list of places is not complete.' }),
    button('Retry', { icon: 'restart', cls: 'small', onClick: () => loadPlaces() })));
  async function loadPlaces() {
    try {
      const data = await gallery.teams.reload();
      if (gone) return;
      const focused = placeProblem.contains(document.activeElement);
      placeProblem.hidden = true;
      fillPlaces(data.units || []);
      if (focused) place.focus();
    } catch (err) {
      console.warn('units not loaded', err);
      if (!gone) placeProblem.hidden = false;
    }
  }
  const extras = h('div', { class: 'stack' });
  const size = h('p', { class: 'hint' });

  // --- models ---
  const fitSoon = debounce(() => checkFit(), 300);
  const standard = modelChoice(null, fitSoon);
  const mode = segmented('Which model', [['one', 'One for all'], ['role', 'By role']], 'one', (value) => {
    perRole = value === 'role';
    renderRoles();
    fitSoon();
  });
  const standardHint = h('p', { class: 'hint' });
  const noProvider = h('div', { class: 'callout callout-warn', hidden: true }, icon('warn'), h('div', null,
    h('p', { text: 'No model provider is set up yet. Programs cannot work without one.' }),
    button('Add a provider', { icon: 'plus', cls: 'small', onClick: () => gallery.actions.openSettings('providers') })));
  const roleList = h('ul', { class: 'tpl-roles', 'aria-label': 'Programs of this team' });
  const roleRows = new Map();

  // --- access ---
  const internetRow = infoToggle(INTERNET_INFO, async (on) => {
    internet = on;
    return true;
  });
  internetRow.set(internet);
  const codingAbout = h('p');
  const coding = h('div', { class: 'callout', hidden: true }, icon('terminal'), h('div', null, codingAbout,
    h('p', { class: 'hint', text: 'With it you can give them coding tasks in their Code tab. Nothing runs there until you start it. You can turn it off for each program in its Settings tab.' })));

  // --- the end of the form ---
  const places = h('p', { class: 'hint' });
  const verdict = h('p', { class: 'tpl-verdict', role: 'status' });
  const problem = h('p', { class: 'field-error', role: 'alert', id: nextId('tpl-setup') });
  const create = button('Create team', { icon: 'check', cls: 'primary', onClick: () => start() });
  const trial = button('Test drive', { icon: 'play', onClick: () => gallery.openTrial(team) });

  const part = (title, ...kids) => {
    const id = nextId('tpl-part');
    return h('section', { class: 'tpl-part', 'aria-labelledby': id }, h('h4', { id, text: title }), kids);
  };
  const node = h('div', { class: 'tpl-page' }, head.node, picker.panel,
    part('Name and place', h('div', { class: 'form-grid' },
      field('Team name', name, { hint: 'If the name is taken, a number is added.' }),
      field('Where to put it', place, { hint: 'You can move it later in Teams.' })), nameProblem, placeProblem, size, extras),
    part('Models', noProvider, mode.node, standardHint, standard.node, roleList),
    part('Access', internetRow.node, h('div', { class: 'callout' }, icon('shield'), h('div', null,
      h('p', { text: 'Steps that can send something out of Cybertron wait for you: the program shows a card with what it wants to do, and goes on only when you approve it.' }),
      h('p', { class: 'hint', text: 'Creating a team never switches messages between programs on. The last page says whether they are on, and lets you change it.' }))), coding),
    part('Ready?', places, verdict, problem));

  const roles = () => rolesOf(team, variant, optional);

  function setVariant(next) {
    variant = next;
    picker.set(next);
    const offered = optionalRoles(team, variant);
    optional = optional.filter((id) => offered.some((r) => r.id === id));
    replace(extras, offered.map((role) => tickRow(optionalInfo(role), optional.includes(role.id), (on) => {
      optional = on ? [...optional, role.id] : optional.filter((id) => id !== role.id);
      renderRoles();
      fitSoon();
    })));
    extras.hidden = !offered.length;
    setText(size, `${variant === 'small' ? 'Small' : 'Large'} version: ${countText(team, variant)}.`);
    fit = null;
    renderRoles();
    checkFit();
  }

  function roleRow(first) {
    const marks = h('span', { class: 'editor-badges' });
    const badge = h('span');
    let marked = null;
    const about = h('p', { class: 'hint tpl-role-model' });
    const reasons = h('ul', { class: 'tpl-reasons' });
    // A role that comes back after a look at the other version still has its own model.
    const slot = h('div', { class: 'tpl-role-own', hidden: true }, own.get(first.id)?.node);
    const choose = button('Own model', { icon: 'edit', cls: 'ghost small', onClick: () => {
      if (own.has(first.id)) {
        own.delete(first.id);
        replace(slot);
      } else {
        const choice = modelChoice(standard.value, fitSoon);
        own.set(first.id, choice);
        replace(slot, choice.node);
      }
      renderRoles();
      fitSoon();
      if (own.has(first.id)) slot.querySelector('select')?.focus();
    } });
    let level = null;
    return {
      node: h('li', { class: 'tpl-role' },
        h('div', { class: 'tpl-role-head' }, h('span', { class: 'tpl-role-name', text: first.title }), marks,
          h('span', { class: 'spacer' }), badge, choose),
        h('p', { class: 'hint', text: first.summary }), about, reasons, slot),
      patch(role) {
        if (marked !== variant) { // the lead of a small team may be its checker, too
          marked = variant;
          replace(marks, roleBadges(role, variant).map((b) => h('span', { class: ['badge', b === 'Lead' ? 'badge-pin' : b === 'Checker' ? 'badge-user' : ''], text: b })));
        }
        const result = fit && (fit.roles || []).find((r) => r.id === role.id);
        const next = result ? result.level : '';
        if (next !== level) {
          level = next;
          replace(badge, result ? fitBadge(next) : null);
        }
        setText(about, result && result.provider_name ? `${result.provider_name}, ${result.model || 'no model chosen'}` : '');
        about.hidden = !about.textContent;
        const lines = result && result.level !== 'none' ? result.reasons || [] : []; // without a provider the page says it once, above
        if (reasons.textContent !== lines.join('')) replace(reasons, lines.map((text) => h('li', { text })));
        reasons.hidden = !lines.length;
        const has = own.has(role.id);
        choose.hidden = !perRole;
        slot.hidden = !perRole || !has;
        const words = has ? 'Use the shared model' : 'Own model';
        setText(choose.querySelector('.btn-label'), words);
        choose.setAttribute('aria-label', `${words}: ${role.title}`);
      },
    };
  }

  function renderRoles() {
    patchList(roleList, roleRows, roles(), (r) => r.id, roleRow);
    setText(standardHint, perRole ? 'Roles without a model of their own use this one.' : 'Every program of the team uses this model.');
    noProvider.hidden = state.providers.length > 0;
    const coders = codingRoles(gallery.data.hooks?.code_tab, team, roles());
    coding.hidden = !coders.length;
    setText(codingAbout, `Heavy coding is turned on for ${nameList(coders.map((r) => r.title))}.`);
    renderEnd();
  }

  function renderEnd() {
    const view = createView(fit, fitProblem);
    setText(create.querySelector('.btn-label'), view.label);
    if (!create.classList.contains('is-busy')) create.disabled = view.disabled;
    verdict.className = `tpl-verdict${view.tone ? ` is-${view.tone}` : ''}`;
    setText(verdict, view.text);
    setText(places, placesText(fit && fit.programs));
    places.hidden = !places.textContent;
  }

  const resources = () => resourcesBody(standard.value,
    new Map(perRole ? [...own].map(([id, choice]) => [id, choice.value]) : []), roles().map((r) => r.id));
  const choices = () => ({ variant, resources: resources(), optional });

  async function checkFit() {
    if (gone) return;
    const mine = (asked += 1);
    try {
      const answer = await api.post(urlOf(team, 'fit'), choices());
      if (gone || mine !== asked) return;
      fit = answer;
      fitProblem = '';
    } catch (err) {
      if (gone || mine !== asked) return;
      fit = null;
      fitProblem = errorText(err);
    }
    renderRoles();
  }

  async function start() {
    problem.textContent = '';
    if (!name.value.trim()) {
      nameProblem.textContent = 'The team needs a name.';
      name.setAttribute('aria-invalid', 'true');
      name.focus();
      return;
    }
    for (const choice of [standard, ...(perRole ? roles().filter((r) => own.has(r.id)).map((r) => own.get(r.id)) : [])]) {
      if (!(await choice.confirm(create, () => !gone && node.isConnected))) return;
    }
    try {
      const data = await busy(create, () => api.post(urlOf(team, 'teams'), { ...choices(), name: name.value.trim(), internet, place: placeOf(place.value) }));
      if (!data) return;
      sent = data.team.id;
      watchTeam(data.team);
      if (!gone && node.isConnected) gallery.openMade(data.team);
    } catch (err) {
      problem.textContent = errorText(err);
      problem.scrollIntoView({ block: 'nearest' }); // the button is always in view, the end of the form is not
      checkFit(); // the grid may be full by now
    } finally {
      renderEnd();
    }
  }

  name.addEventListener('input', () => {
    name.removeAttribute('aria-invalid');
    nameProblem.textContent = '';
    problem.textContent = '';
  });
  subs.on('providers', () => {
    standard.refresh();
    for (const choice of own.values()) choice.refresh();
    renderRoles();
    fitSoon();
  });
  for (const topic of ['program.deleted', 'template.team']) subs.on(topic, fitSoon); // the free places

  fillPlaces(null);
  loadPlaces();
  setVariant(variant);

  return {
    node,
    title: 'Add a team',
    actions: [trial, create],
    choices,
    get sent() {
      return sent;
    },
    focus: () => head.heading.focus(),
    /** Shown again: the version may have been switched on another page. */
    enter() {
      sent = null;
      if (gallery.variant !== variant) setVariant(gallery.variant);
      else checkFit();
    },
    dispose() {
      gone = true;
      subs.dispose();
    },
  };
}

// --- a team that is being made ------------------------------------------------------------

const watched = new Map(); // id → stop(): teams this page has started; the end is told also when the gallery is closed
const onScreen = new Set(); // ids whose page is open
const TOLD = 'cybertron.templates.told'; // the newest failed team this browser has told the user about
const TELL_HOURS = 24;

const markTold = (id) => {
  if (id > (Number(storage.get(TOLD, 0)) || 0)) storage.set(TOLD, id);
};
const tellFailed = (team) => {
  markTold(team.id);
  toast(`The team ${team.name} was not made. ${team.detail || ''}`.trim(), { kind: 'error', timeout: 0 });
};

/** When Cybertron is opened: go on watching a team that is being made, and tell about one that failed meanwhile. */
export async function followTeams() {
  let teams;
  try {
    teams = listOf(await api.get('/api/templates/teams'), 'teams'); // the newest first
  } catch (err) {
    console.warn('teams that are being made not loaded', err);
    return;
  }
  for (const team of teams) watchTeam(team);
  // A failed team stays in the list, so a mark that is not there is from another installation at this address.
  const mark = Number(storage.get(TOLD, 0)) || 0;
  if (mark && !teams.some((t) => t.id === mark)) storage.remove(TOLD);
  const told = teams.some((t) => t.id === mark) ? mark : 0;
  const failed = teams.find((t) => t.state === 'failed');
  const age = failed ? Date.now() - (parseTime(failed.ended_at || failed.created_at)?.getTime() || 0) : Infinity;
  if (failed && failed.id > told && age < TELL_HOURS * 3600000) tellFailed(failed);
}

/** Tell the user how it ended, unless the page of the team is open and shows it. */
export function watchTeam(team) {
  if (watched.has(team.id) || team.state !== 'making') return;
  const subs = scope();
  const stop = () => {
    subs.dispose();
    watched.delete(team.id);
  };
  const look = (now) => {
    if (!watched.has(team.id) || !now || now.id !== team.id || now.state === 'making') return; // told already, or not the end
    stop();
    if (onScreen.has(team.id)) return;
    if (now.state === 'ready') toast(`The team ${now.name} is ready.`, { kind: 'ok', timeout: 9000 });
    else tellFailed(now);
  };
  watched.set(team.id, stop);
  subs.on('template.team', look);
  // After a lost connection the event may have been missed.
  subs.on('resync', () => api.get('/api/templates/teams').then((data) => look(listOf(data, 'teams').find((t) => t.id === team.id)), () => {}));
}

/** Progress while the team is made, then the ways to go on. Returns a page. */
export function madePage(gallery, first) {
  const subs = scope();
  const template = gallery.data.teams.find((t) => t.id === first.template) || { id: first.template, name: first.name, roles: [] };
  let team = first;
  let drawn = '';
  let teams = null; // GET /api/teams, once the team is ready
  const head = pageHead(template, { title: first.name, back: () => gallery.home(), backLabel: 'All teams' });
  const live = h('p', { class: 'tpl-live', role: 'status' });
  const bar = h('progress', { class: 'tpl-progress', max: 100, 'aria-label': 'Progress' });
  const count = h('span', { class: 'hint' });
  const making = h('div', { class: 'tpl-making' }, bar, count,
    h('p', { class: 'hint', text: 'You can close this window. The team is made in the background, and you are told when it is ready.' }));
  const result = h('div', { class: 'stack' });
  const node = h('div', { class: 'tpl-page' }, head.node, live, making, result);
  const actions = h('div', { class: 'tpl-actions' });

  const leave = (then) => async () => {
    if (await gallery.close()) then();
  };
  const openUnit = () => {
    state.showUnit = team.unit_id;
    gallery.actions.navigate({ view: 'teams', page: 'org' });
    emit('teams.unit'); // for the page that is open already; a new one looks when it has loaded
  };

  function readyParts() {
    const lead = leadOf(team, teams && teams.units, getProgram);
    const leadName = getProgram(lead)?.name || 'the lead';
    const waiting = linksToConfirm(team, teams);
    const on = state.teams.enabled;
    const coding = codingText(team, (id) => getProgram(id)?.name || `Program ${id}`);
    return [
      team.detail ? h('div', { class: 'callout callout-warn' }, icon('warn'), h('div', null, h('p', { text: team.detail }))) : null,
      h('ul', { class: 'tpl-made', 'aria-label': 'Programs of this team' }, team.program_ids.map((id) => {
        const program = getProgram(id);
        return h('li', null, avatar(program || { name: '?' }, 'sm'), h('span', { class: 'tpl-role-name', text: program?.name || `Program ${id}` }),
          id === lead ? h('span', { class: 'badge badge-pin', text: 'Lead' }) : null);
      })),
      h('div', { class: ['callout', on ? '' : 'callout-warn'] }, icon(on ? 'check' : 'warn'), h('div', null,
        h('p', { text: on ? `Messages between programs are on, so ${leadName} can hand out work to the team.`
          : `Messages between programs are off. Until you switch them on, ${leadName} cannot hand out work to the team.` }),
        on ? null : button('Switch messages on', { icon: 'link', cls: 'small', onClick: () => switchMessagesOn() }))),
      waiting ? h('div', { class: 'callout callout-warn' }, icon('link'), h('div', null,
        h('p', { text: `${plural(waiting, 'link')} in this team ${waiting === 1 ? 'waits' : 'wait'} for your confirmation, because the programs can get at different things.` }),
        button('Look at them', { cls: 'small', onClick: leave(() => gallery.actions.navigate({ view: 'teams', page: 'needs', chainId: null })) }))) : null,
      coding ? h('div', { class: 'callout' }, icon('terminal'), h('div', null, h('p', { text: coding }))) : null,
      h('p', { class: 'hint', text: `Give your first request to ${leadName}. The lead plans the work and brings you the result.` }),
    ];
  }

  async function switchMessagesOn() {
    try {
      if (!gallery.teams.data) await gallery.teams.reload();
      switchOnDialog(gallery.teams);
    } catch (err) {
      toastError(err);
    }
  }

  function render() {
    const view = progressView(team);
    making.hidden = team.state !== 'making';
    bar.value = view.percent;
    setText(count, view.count);
    setText(live, team.state === 'making' ? `${view.text}…` : team.state === 'ready' ? 'The team is ready.' : 'The team was not made.');
    live.classList.toggle('is-good', team.state === 'ready');
    live.classList.toggle('is-bad', team.state === 'failed');
    setText(head.heading, team.name);
    // Rebuilt only when something in it has changed, so that the focus stays where it is.
    const names = team.program_ids.map((id) => getProgram(id)?.name);
    const key = JSON.stringify([team.state, team.detail, team.coding, names, state.teams.enabled, leadOf(team, teams && teams.units, getProgram), linksToConfirm(team, teams)]);
    if (key === drawn) return;
    drawn = key;
    const hadFocus = result.contains(document.activeElement) || actions.contains(document.activeElement);
    if (team.state === 'ready') {
      const lead = leadOf(team, teams && teams.units, getProgram);
      replace(result, readyParts());
      replace(actions, button('Open in Teams', { icon: 'team', onClick: leave(openUnit) }),
        lead == null ? null : button('Open the lead\'s chat', { icon: 'send', cls: 'primary', onClick: leave(() => gallery.actions.navigate({ view: 'program', programId: lead, tab: 'chat' })) }));
    } else if (team.state === 'failed') {
      markTold(team.id);
      replace(result, h('div', { class: 'callout callout-warn' }, icon('warn'), h('div', null, h('p', { text: team.detail || 'Something went wrong.' }))));
      replace(actions, template.roles.length ? button('Back to the set-up', { icon: 'back', cls: 'primary', onClick: () => gallery.openSetup(template) }) : button('All teams', { onClick: () => gallery.home() }));
    } else {
      replace(result);
      replace(actions, button('Close', { onClick: () => gallery.close() }));
    }
    if (hadFocus && !node.contains(document.activeElement) && !actions.contains(document.activeElement)) head.heading.focus();
  }

  async function loadTeams() {
    try {
      teams = await gallery.teams.reload();
    } catch (err) {
      console.warn('teams not loaded', err);
    }
    if (node.isConnected) render();
  }

  function take(now) {
    if (!now || now.id !== team.id) return;
    const before = team.state;
    team = now;
    render();
    if (before === 'making' && now.state !== 'making') {
      gallery.reload();
      if (now.state === 'ready') loadTeams();
    }
  }
  const ask = () => api.get('/api/templates/teams').then((data) => take(listOf(data, 'teams').find((t) => t.id === team.id)), () => {});
  subs.on('template.team', take);
  subs.on('resync', ask);
  subs.on('teams', debounce(() => {
    if (team.state === 'ready' && node.isConnected) loadTeams();
  }, 150));
  subs.on('programs', () => {
    if (team.state === 'ready') render();
  });
  onScreen.add(team.id);
  render();
  if (team.state === 'ready') loadTeams();
  else ask(); // it may have gone on since the answer this page was opened with

  return {
    node,
    title: 'Add a team',
    actions: [actions],
    focus: () => head.heading.focus(),
    destroy() {
      onScreen.delete(team.id);
      subs.dispose();
    },
  };
}
