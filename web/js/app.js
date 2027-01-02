// CYBERTRON single-page app: boot, topbar, routing, live state.
//
// Routes (location.hash):  #/grid   |   #/teams/<page>/<chain>   |   #/program/<id>/<tab>   |   #/  (last or first program)

import { api, errorText, handleUnauthorized, fetchAuth, authMode } from './api.js';
import { EventStream } from './events.js';
import { add, $, h, button, icon, replace, storage } from './dom.js';
import { state, on, emit, applySnapshot, applyEvent, setConn, setRoute, getProgram, programList } from './store.js';
import { toast, toastError, confirmDialog } from './modal.js';
import { initSidebar } from './views/sidebar.js';
import { mountProgram, isTab } from './views/program.js';
import { mountGrid } from './views/grid.js';
import { mountTeams } from './views/teams.js';
import { openTeamGallery } from './views/teams-gallery.js';
import { followTeams } from './views/teams-gallery-setup.js';
import { parseTeamsRoute, teamsHash } from './teams-model.js';
import { openSettings, refreshProviders } from './views/settings.js';
import { openWizard } from './wizard.js';
import { modelOf } from './provider-presets.js';
import { initComputerPane } from './desktop.js';
import { initApprovalsIndicator } from './approvals.js';
import { initSecretsIndicator, refreshSecrets } from './views/secrets.js';

const KEY_LAST = 'cybertron.last';

const app = $('#app');
const centre = $('#centre');
const statusText = $('#grid-status-text');
const connLight = $('#conn-light');
const killBtn = $('#btn-kill');
const gridBtn = $('#btn-grid');
const teamsBtn = $('#btn-teams');
const teamsCount = h('span', { class: 'count', hidden: true });

let pane = null;
let mounted = null; // {kind: 'program'|'grid'|'teams'|'welcome'|'loading'|'error', programId?, view?}
let currentHash = '';
let routing = false;

// --- routing ------------------------------------------------------------------------------

function parseHash(hash) {
  const parts = String(hash || '').replace(/^#\/?/, '').split('/').filter(Boolean);
  if (parts[0] === 'grid') return { view: 'grid', programId: null, tab: 'chat' };
  if (parts[0] === 'teams') return { view: 'teams', programId: null, tab: 'chat', ...parseTeamsRoute(parts.slice(1)) };
  if (parts[0] === 'program' && /^\d+$/.test(parts[1] || '')) {
    return { view: 'program', programId: Number(parts[1]), tab: isTab(parts[2]) ? parts[2] : 'chat' };
  }
  return { view: 'program', programId: null, tab: 'chat' };
}

function hashFor(route) {
  if (route.view === 'grid') return '#/grid';
  if (route.view === 'teams') return teamsHash(route);
  if (route.programId == null) return '#/';
  return `#/program/${route.programId}/${route.tab || 'chat'}`;
}

function navigate(route) {
  const hash = hashFor(route);
  if (window.location.hash === hash) applyRoute();
  else window.location.hash = hash;
}

function defaultProgramId() {
  const last = storage.get(KEY_LAST, null);
  if (last && getProgram(last.programId)) return last.programId;
  const programs = programList();
  return programs.length ? programs[0].id : null;
}

function unmount() {
  if (mounted && mounted.view) mounted.view.destroy();
  mounted = null;
  replace(centre);
}

function showWelcome() {
  unmount();
  document.title = 'CYBERTRON';
  // A provider saved through LIST MODELS without a model is not a connected model yet.
  const anyProvider = state.providers.length > 0;
  const hasProvider = state.providers.some((p) => modelOf(p));
  const step = (done, num, title, text, action) => h('li', { class: ['welcome-step', done ? 'is-done' : ''] },
    h('span', { class: 'step-num' }, done ? icon('check') : String(num)),
    h('div', { class: 'step-text' }, h('h3', { text: title }), h('p', { class: 'muted', text })),
    action);
  add(centre, h('div', { class: 'welcome scroll-view' },
    h('div', { class: 'panel welcome-panel' },
      h('p', { class: 'label', text: 'Greetings, user' }),
      h('h1', { text: 'Welcome to the grid' }),
      h('p', { class: 'welcome-lead', text: 'Programs are AI workers. Each one gets its own Linux desktop, browser and terminal inside this VM. You watch them work live, take the controls when needed, and shape them with markdown brain files.' }),
      h('ol', { class: 'welcome-steps' },
        step(hasProvider, 1, 'Connect a model', anyProvider && !hasProvider
          ? 'Your provider has no model yet. Open Providers, pick a model and press Save.'
          : 'Point the grid at DeepSeek, Claude, OpenAI, or a corporate or local endpoint of your own.',
          button(anyProvider ? 'Providers' : 'Add provider', { icon: 'settings', cls: hasProvider ? 'ghost' : 'primary', onClick: () => openSettings('providers') })),
        step(false, 2, 'Create your first program', 'Name it, give it a role and a starting identity. Its desktop boots in seconds.',
          button('New program', { icon: 'plus', cls: hasProvider ? 'primary' : '', onClick: newProgram }))))));
  mounted = { kind: 'welcome' };
}

function showLoading() {
  unmount();
  add(centre, h('div', { class: 'state-block boot-state' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Entering the grid…' })));
  mounted = { kind: 'loading' };
}

function showBootError(err) {
  unmount();
  add(centre, h('div', { class: 'state-block is-error boot-state' }, icon('warn', 'big'),
    h('h2', { text: 'Cannot reach the grid' }),
    h('p', { class: 'muted', text: errorText(err) }),
    button('Retry', { icon: 'restart', cls: 'primary', onClick: () => boot() })));
  mounted = { kind: 'error' };
}

function press(btn, pressed) {
  btn.classList.toggle('is-on', pressed);
  btn.setAttribute('aria-pressed', String(pressed));
}

async function applyRoute() {
  if (routing) return;
  routing = true;
  try {
    const target = parseHash(window.location.hash);
    // Leaving a view with unsaved work? Ask, and put the URL back if the user stays.
    const leavingProgram = mounted && mounted.kind === 'program'
      && (target.view !== 'program' || target.programId !== mounted.programId || target.tab !== state.route.tab);
    if (leavingProgram && mounted.view.canLeave) {
      const ok = await mounted.view.canLeave();
      if (!ok) {
        window.history.replaceState(null, '', currentHash || hashFor(state.route));
        return;
      }
    }
    currentHash = window.location.hash;

    if (!state.ready) {
      if (!mounted || mounted.kind !== 'error') showLoading();
      return;
    }

    press(gridBtn, target.view === 'grid');
    press(teamsBtn, target.view === 'teams');
    if (target.view === 'teams') {
      if (!mounted || mounted.kind !== 'teams') {
        unmount();
        mounted = { kind: 'teams', view: mountTeams(centre, target, { navigate, openSettings, newProgram }) };
      } else {
        mounted.view.setRoute(target);
      }
      pane.setProgram(null);
      setRoute(target);
      return;
    }
    if (target.view === 'grid') {
      if (!mounted || mounted.kind !== 'grid') {
        unmount();
        mounted = { kind: 'grid', view: mountGrid(centre, { newProgram }) };
      }
      pane.setProgram(null);
      setRoute(target);
      return;
    }

    let programId = target.programId;
    if (programId == null || !getProgram(programId)) {
      const fallback = defaultProgramId();
      if (fallback == null) {
        pane.setProgram(null);
        setRoute({ view: 'program', programId: null, tab: 'chat' });
        showWelcome();
        return;
      }
      if (programId != null) toast('That program no longer exists.', { kind: 'info' });
      programId = fallback;
      const fixed = hashFor({ view: 'program', programId, tab: target.tab });
      window.history.replaceState(null, '', fixed);
      currentHash = fixed;
    }
    const route = { view: 'program', programId, tab: target.tab };
    if (mounted && mounted.kind === 'program' && mounted.programId === programId) {
      mounted.view.setTab(route.tab);
    } else {
      unmount();
      pane.setProgram(programId);
      mounted = { kind: 'program', programId, view: mountProgram(centre, programId, route.tab, { pane, navigate, openSettings }) };
    }
    pane.setProgram(programId);
    setRoute(route);
    storage.set(KEY_LAST, { programId, tab: route.tab });
  } finally {
    routing = false;
  }
}

function newProgram() {
  openWizard({ navigate, openSettings });
}

// --- topbar -------------------------------------------------------------------------------

function renderStatus() {
  const programs = programList();
  const working = programs.filter((b) => b.status === 'working').length;
  let text;
  let light = 'on';
  if (state.conn === 'offline') {
    text = 'Link lost — reconnecting';
    light = 'bad';
  } else if (!state.ready) {
    text = 'Connecting to the grid…';
    light = '';
  } else if (state.kill) {
    text = 'Grid halted — all programs stopped';
    light = 'bad';
  } else {
    const host = state.hostname ? `${state.hostname} · ` : '';
    text = `${host}${programs.length} program${programs.length === 1 ? '' : 's'} · ${working} working`;
  }
  statusText.textContent = text;
  connLight.className = `light ${light}`;
  document.body.classList.toggle('conn-offline', state.conn === 'offline');
}

function renderKill() {
  document.body.classList.toggle('killed', state.kill);
  replace(killBtn, icon('power'), h('span', { class: 'btn-label', text: state.kill ? 'Release' : 'Kill' }));
  killBtn.title = state.kill
    ? 'The kill switch is on. Click to let programs run again.'
    : 'Kill switch: stop every program now and refuse new runs';
  killBtn.setAttribute('aria-pressed', String(state.kill));
  renderStatus();
}

function renderTeams() {
  const needs = state.teams.needs_you;
  teamsCount.hidden = !needs;
  teamsCount.textContent = String(needs);
  teamsBtn.setAttribute('aria-label', needs ? `Teams, ${needs} waiting for you` : 'Teams');
}

async function toggleKill() {
  const turnOn = !state.kill;
  if (!turnOn) {
    const yes = await confirmDialog({
      title: 'Release the kill switch',
      message: 'Allow programs to run again?',
      detail: 'Stopped runs do not resume by themselves; routines fire again on their next schedule.',
      confirmLabel: 'Release',
    });
    if (!yes) return;
  }
  killBtn.disabled = true;
  try {
    await api.post('/api/kill', { on: turnOn });
    if (turnOn) toast('Kill switch on. Every run was stopped.', { kind: 'error', timeout: 6000 });
  } catch (err) {
    toastError(err, 'Kill switch failed');
  } finally {
    killBtn.disabled = false;
  }
}

// --- live state ---------------------------------------------------------------------------

let syncing = false;
const queued = [];
let stream = null;

/**
 * Load /api/state. Events that arrive while the snapshot is in flight are queued and replayed
 * on top of it, so nothing is lost and nothing stale overwrites newer data.
 */
async function resync({ announce }) {
  if (syncing) return;
  syncing = true;
  const wasReady = state.ready;
  try {
    const snap = await api.get('/api/state');
    applySnapshot(snap);
    if (wasReady && announce) emit('resync');
    emit('secrets.stale');
  } finally {
    syncing = false;
    for (const [type, data] of queued.splice(0)) applyEvent(type, data);
  }
}

function startStream() {
  if (stream) return;
  stream = new EventStream('/api/events', {
    onState: (conn) => setConn(conn),
    onUnauthorized: () => {
      // Password login: off to the login page. No login: a 401 cannot happen; if it does,
      // say so once and stay put (the stream has stopped, nothing loops).
      if (authMode() === 'none') {
        toast('The grid refused the live connection (401) although it has no login. Reload the page.', { kind: 'error' });
      } else {
        handleUnauthorized();
      }
    },
    onEvent: (type, data) => {
      if (syncing) queued.push([type, data]);
      else applyEvent(type, data);
    },
    onOpen: () => {
      resync({ announce: true }).catch((err) => {
        if (err && err.status === 401 && authMode() !== 'none') return;
        console.warn('resync failed', err);
        window.setTimeout(() => resync({ announce: true }).catch(() => {}), 3000);
      });
    },
  });
  stream.start();
}

async function boot() {
  showLoading();
  renderStatus();
  let auth;
  try {
    auth = await fetchAuth();
  } catch (err) {
    showBootError(err);
    return;
  }
  // No login (the default): straight into the grid, whatever else the reply says.
  const open = Boolean(auth) && auth.auth === 'none';
  if (!open && (!auth || auth.setup_required || !auth.authenticated)) {
    window.location.replace('/login.html');
    return;
  }
  try {
    await resync({ announce: false });
  } catch (err) {
    if (err && err.status === 401 && !open) return;
    showBootError(err);
    return;
  }
  document.body.classList.remove('app-loading');
  startStream();
  followTeams();
  await applyRoute();
}

function init() {
  pane = initComputerPane($('#computer'), app);
  initSidebar($('#sidebar'), { newProgram, addTeam: () => openTeamGallery({ navigate, openSettings }) });
  initApprovalsIndicator($('#btn-approvals'), { openProgram: (programId, tab = 'chat') => navigate({ view: 'program', programId, tab }) });

  initSecretsIndicator($('#btn-secrets'), { openSettings });

  gridBtn.addEventListener('click', () => {
    if (state.route.view === 'grid') navigate({ view: 'program', programId: defaultProgramId(), tab: 'chat' });
    else navigate({ view: 'grid' });
  });
  teamsBtn.addEventListener('click', () => {
    // Pressed again it goes back, like Grid view, unless something waits on a page that is not open.
    const waits = state.teams.needs_you && state.route.page !== 'needs';
    if (state.route.view === 'teams' && !waits) navigate({ view: 'program', programId: defaultProgramId(), tab: 'chat' });
    else navigate({ view: 'teams', page: state.teams.needs_you ? 'needs' : 'org' });
  });
  // On a narrow window only the icons show; the words stay for screen readers.
  const settingsBtn = $('#btn-settings');
  replace(teamsBtn, icon('team'), h('span', { class: 'btn-label', text: 'Teams' }), teamsCount);
  replace(gridBtn, icon('grid'), h('span', { class: 'btn-label', text: 'Grid view' }));
  replace(settingsBtn, icon('settings'), h('span', { class: 'btn-label', text: 'Settings' }));
  settingsBtn.addEventListener('click', () => openSettings());
  killBtn.addEventListener('click', toggleKill);
  window.addEventListener('hashchange', applyRoute);

  on('kill', renderKill);
  on('conn', renderStatus);
  on('teams', renderTeams);
  on('programs', () => {
    renderStatus();
    // First program created, or the open program vanished: re-evaluate what to show.
    if (!state.ready || !mounted) return;
    const gone = mounted.kind === 'program' && !getProgram(mounted.programId);
    if (gone) {
      unmount();
      navigate({ view: 'program', programId: defaultProgramId(), tab: 'chat' });
    } else if (mounted.kind === 'welcome' && state.programs.size) {
      applyRoute();
    }
  });
  on('program', renderStatus);
  on('providers', () => {
    if (mounted && mounted.kind === 'welcome') showWelcome();
  });
  on('providers.stale', () => {
    refreshProviders().catch((err) => console.warn('provider refresh failed', err));
  });

  on('secrets.stale', () => {
    refreshSecrets().catch((err) => console.warn('asking about the stored secrets failed', err));
  });

  renderKill();
  boot();
}

init();
